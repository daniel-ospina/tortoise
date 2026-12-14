"""`tools/record_tenant_count.py` — the #15170 artifact, and the guard on it.

What these pin, and WHY each one is a falsifier rather than a style check:

1. A **scoped** count is the only count the tool trusts, and it is scoped by
   `record_projection.scope_connection` — the one declaration — not by a local
   copy of the predicate. If that seam is ever re-implemented here, the tool
   stops proving anything about the boundary.
2. The **unscoped** count is still taken, and reported, because that number is
   the artifact `#15170` was filed on: `raw 0 / scoped N` on one connection is
   the demonstration. A future "simplification" that drops the raw read makes
   the trap invisible again, which is the whole defect.
3. An **empty** record is `EMPTY-SCOPE-UNJUDGED`, not healthy and not a gap,
   unless a graph residency is supplied — `#13082`'s shape: a count is a fact
   about one store and emptiness is a fact about two.
4. `RECORD-GAP` (graph non-empty, record empty) is the state `#15170` believed
   the deployment was in; it must be reachable and must exit `3`.
5. Unarmed is a NAMED state with its own exit, never `0`.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

#: A count AGGREGATE — `count(*)` in ANY spelling (`COUNT(*)`, `count (*)`,
#: `count( * )`, `"count"(*)`) AND `count(1)` / `count(id)` / `count(DISTINCT x)`,
#: schema-qualified (`pg_catalog.count(*)`) included. The bound/transaction pins
#: decide which handles NEEDED a bound from this match, so a literal lowercase
#: substring let a differently-spelled count ride on an unbound handle with every
#: assertion green (#15206 review cycle 4).
#: ⛔ The `*` argument is NOT part of the match: the argument a second count site
#: picks is exactly as unconstrained as its spelling, and a `count(1)` is an
#: unbounded scan too — measured on this branch before the widening: a stray first
#: handle running `SELECT count(1) FROM public.point`, with no `set_config` on it,
#: left all 35 green.
#: A quoted identifier (`"count"(…)`) folds to the same function in Postgres and
#: escaped the unquoted match — the lookbehind (not `\b`) is what lets the quote
#: through while still refusing a longer name (`recount(…)`).
_COUNTS_SQL = re.compile(r'(?<![A-Za-z0-9_])"?count"?\s*\(', re.IGNORECASE).search

#: The record TABLE a statement reads (`… FROM public.<table>`). The artifact
#: claims are per-table, so "the census ran eight statements" is not the property
#: — "it read each of the eight tables" is, and only the second one refuses a
#: census that counts ONE table eight times (#15271 review cycle 3).
#: ⛔ Spelling-tolerant for the same reason `_COUNTS_SQL` is, and NOT anchored on
#: `FROM`: `public."point"`, `"public"."point"`, `public . point`,
#: `FROM ONLY public.point`, `FROM ONLY (public.point)` and
#: `… JOIN public.point ON true` all read the same table. A `from\s+…`-anchored
#: form matched exactly one table per statement, so those three spellings were
#: unbounded scans it could not see — and it refused a tool that merely QUOTED its
#: identifier (#15271 review cycle 4; #15279 review). Any schema-qualified
#: mention is a hit, which is fail-closed for a read-only census tool.
_TABLE_READ_SQL = re.compile(r'"?public"?\s*\.\s*"?([a-z_][a-z0-9_]*)"?',
                             re.IGNORECASE)


#: A statement that may install the scan bound, keyed on the CALL and not on the
#: word `statement_timeout` appearing anywhere in the text — a text match both
#: MISSED the parametrised form (`set_config(%s, %s, true)`, the shape the tool's
#: own docstring recommends) and MIS-read `current_setting('statement_timeout')`,
#: which only reads the setting (#15279 review cycle 2).
_SET_CONFIG_SQL = re.compile(r"\bset_config\s*\(", re.IGNORECASE).search


#: A timeout value and its unit. Postgres accepts a bare integer as ms and
#: unit-suffixed literals (`'30s'`), so the VALUE is what decides whether a bound
#: exists — not the keyword that set it.
#: All SIX units Postgres documents for a time GUC (`us`, `ms`, `s`, `min`, `h`,
#: `d`). `d` was missing, so `'1d'` — a 24-hour bound installed over the
#: documented one — read as unreadable and, with the old permissive fallback, was
#: simply IGNORED: both the cover-value pin and the session-leak pin stayed green
#: (#15279 review cycle 8, the same class as the cycle-6 `'0s'` hole).
_TIMEOUT_UNITS = {"us": 0.001, "ms": 1, "s": 1000, "min": 60_000,
                  "h": 3_600_000, "d": 86_400_000}


def _timeout_ms(value) -> int | None:
    """The timeout `value` means in ms: `0` for a removal, `None` for UNREADABLE.

    The two are different answers and must not be merged: a well-formed
    non-positive value (`0`, `'0s'`, `'0d'`) REMOVES the bound, while a value this
    file cannot read leaves the question open — which the pin treats as "not
    proven bounded" (`unknown_bound`), not as a pass.

    ⛔ `0` DISABLES the timeout and `DEFAULT` restores the role default (0 on the
    app role): both REMOVE the bound without the word `RESET`, exactly as
    `DISCARD ALL` does. A model that only recognised `RESET` graded those runs
    covered while all 24 counts ran unbounded (#15279 review cycle 5).
    """
    if value is None:
        return None
    text = str(value).strip().strip("'").strip().lower()
    if text in ("default", "none"):
        return 0                     # restores the role default: no bound at all

    #: ⛔ The LEADING token decides, and the return value distinguishes the two
    #: cases the model must not confuse: a well-formed non-positive value is a
    #: REMOVAL and returns 0 (`'0s'`, `'0ms'`, `'000'` — a unit suffix does not make
    #: zero not-zero, and treating those as unparseable shipped 24 unbounded counts
    #: green), while a value this file cannot read returns None and changes nothing.
    #: Trailing text is ignored, so `30000 -- a comment` is the same bound.
    digits = re.match(r"(-?\d+(?:\.\d+)?)\s*([a-z]*)", text)
    if digits is None:
        return None
    unit = digits.group(2) or "ms"
    if unit not in _TIMEOUT_UNITS:
        return None
    return max(0, int(float(digits.group(1)) * _TIMEOUT_UNITS[unit]))


def _bound_effect(sql: str, params) -> tuple[str | None, int | None]:
    """`(kind, ms)` for this statement string — scanning EVERY `;`-segment.

    ⛔ A statement string may carry several commands (`SELECT 1; RESET ALL`), and
    only the last relevant one survives — a head-only read missed a removal that
    was not the first token (#15279 review cycle 8). A `ROLLBACK`/`COMMIT`/`END`/
    `ABORT` segment is a transaction END and must clear the local bound, exactly as
    the Python methods do.
    """
    effect: tuple[str | None, int | None] = (None, None)
    for segment in [p for p in sql.split(";") if p.strip()] or [sql]:
        found = _single_bound_effect(segment, params)
        if found[0] is not None:
            effect = found
    return effect


def _single_bound_effect(sql: str, params) -> tuple[str | None, int | None]:
    """`(kind, ms)` for ONE statement."""
    text = sql.lower()
    stripped = text.strip().rstrip(";").rstrip()
    if re.match(r"(rollback|commit|end|abort)\b", stripped):
        return ("end", None)
    if stripped.startswith("discard"):
        return ("clear", None) if "all" in stripped else (None, None)
    if stripped.startswith("reset"):
        #: `RESET statement_timeout` RESTORES the role default (0 on the app
        #: role), so it REMOVES the bound. A model that only tracked installs
        #: kept `local_bound = True` after a reset and reported 24 unbounded
        #: counts as covered (#15279 review cycle 3).
        return ("clear", None) if ("statement_timeout" in text
                                   or stripped.startswith("reset all")) else (None, None)
    if _SET_CONFIG_SQL(sql) is not None:
        #: `set_config(name, value, is_local)` — every argument may be a literal
        #: or a BIND, and text may FOLLOW the call (`…, true), 1`). So the three
        #: arguments are parsed out of the call itself, with binds substituted in
        #: order, rather than by counting binds or by testing the statement's
        #: tail: both of those graded a correct tool as a REMOVAL, with a cause
        #: that was false (`#15279` review cycle 6).
        args = _set_config_args(sql, params)
        if args is None:
            return (None, None)
        name, value, locality = args
        if name.strip().strip("'").lower() != "statement_timeout":
            return (None, None)
        ms = _timeout_ms(value)
        if ms == 0:
            return ("clear", None)          # a REMOVAL, stated by its VALUE
        if ms is None:
            #: UNPARSEABLE is not a removal — but it is also not a PASS. A pin
            #: cannot prove a read is bounded by a value it cannot read, so the
            #: model records the doubt and the read pin refuses (`unknown_bound`).
            #: The permissive fallback ("leave the model alone") shipped a 24-hour
            #: `'1d'` bound green (#15279 review cycle 8).
            return ("unknown", None)
        local = locality.strip().strip("'").lower() in ("true", "t", "1", "on", "yes")
        return ("local" if local else "session", ms)
    if stripped.startswith("set"):
        #: The NAME check is an explicit early-out, and it is now BELT to the value
        #: arm's braces rather than the only guard: before the value arm existed,
        #: `SET LOCAL search_path` was graded as the scan bound (an unbounded bare
        #: read shipped GREEN) and `SET search_path` as a leak (a correct tool
        #: refused with a false cause) (#15279 review cycle 4). A `SET` of another
        #: setting now also fails to parse a value, which alone would leave the
        #: model untouched — measured: dropping this check reddens no test, so it is
        #: kept for legibility, not as the load-bearing condition.
        if "statement_timeout" not in text:
            return (None, None)
        installed = re.search(r"statement_timeout\s*(?:=|to)\s*(.+?)\s*;?$", stripped)
        if installed is None:
            return (None, None)
        ms = _timeout_ms(_resolve_binds(installed.group(1), params))
        if ms == 0:
            return ("clear", None)
        if ms is None:
            return ("unknown", None)         # unreadable — the pin refuses
        local = re.sub(r"\s+", " ", stripped).startswith("set local")
        return ("local" if local else "session", ms)
    return (None, None)


def _resolve_binds(fragment: str, params) -> str:
    """Substitute `%s` placeholders in `fragment` with `params`, in order."""
    for value in [str(v) for v in (params or ())]:
        if "%s" not in fragment:
            break
        fragment = fragment.replace("%s", value, 1)
    return fragment


def _set_config_args(sql: str, params) -> list[str] | None:
    """The three arguments of the `set_config(...)` CALL, binds resolved.

    Parsed from the call itself, so text after its closing paren is irrelevant and
    a literal argument is as valid as a bind — the two shapes the tail test and
    the bind-count heuristic refused with a false cause (#15279 review cycle 6).
    """
    match = _SET_CONFIG_SQL(sql)
    if match is None:
        return None
    args: list[str] = []
    current: list[str] = []
    depth, quote = 1, None
    for char in sql[match.end():]:
        if quote is not None:
            current.append(char)
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
            current.append(char)
        elif char == "(":
            depth += 1
            current.append(char)
        elif char == ")":
            depth -= 1
            if depth == 0:
                args.append("".join(current))
                break
            current.append(char)
        elif char == "," and depth == 1:
            args.append("".join(current))
            current = []
        else:
            current.append(char)
    if len(args) < 3:
        return None
    #: Binds are consumed POSITIONALLY across the argument list, not per argument:
    #: `set_config(%s, %s, true)` puts the name in the first `%s` and the value in
    #: the second, and a per-argument substitution fed the same first value to
    #: both — which graded a correct call as a removal (measured while writing
    #: this).
    values = [str(v) for v in (params or ())]
    resolved, next_value = [], 0
    for raw in args[:3]:
        parts = raw.split("%s")
        pieces = [parts[0]]
        for tail in parts[1:]:
            pieces.append(values[next_value] if next_value < len(values) else "%s")
            next_value += 1
            pieces.append(tail)
        resolved.append("".join(pieces).strip())
    return resolved


def _bound_kind(sql: str, params) -> str | None:
    """This statement's effect on the bound — every kind `_bound_effect` returns.

    `"local"` / `"session"` install it, `"clear"` removes it, `"end"` ends the
    transaction that carries a local one, `"unknown"` installs a value this file
    cannot read (the read pin REFUSES that), and None means "not a bound".
    """
    return _bound_effect(sql, params)[0]


#: A statement that reads ANY record table must be seen however its FROM clause is
#: spelled. Matching the first token after `FROM`/`JOIN` alone missed
#: `FROM ONLY point` (the token is `only`) and every table after the first in a
#: comma list — measured GREEN before this form (#15279 review cycle 4). The
#: presence test is `FROM`/`JOIN` somewhere AND a record-table name as a WORD:
#: fail-closed for a read-only census tool, and it cannot fire on the tenant
#: prologue (whose unqualified tables are `pg_roles`/`pg_class`/`pg_namespace`).
_HAS_FROM_SQL = re.compile(r"\b(?:from|join)\b", re.IGNORECASE).search
#: `TABLE point` reads a table with no `FROM` at all — the shorthand had no
#: matcher, so an unbounded read through it was invisible (#15279 review cycle 5).
_TABLE_ONLY_SQL = re.compile(r"\btable\s+\"?([a-z_][a-z0-9_]*)\"?", re.IGNORECASE).search


def _reads_record_table(sql: str) -> bool:
    """Does this statement read a record table — qualified OR bare?

    The qualified matcher cannot see a read made unqualified by
    `SET search_path TO public` (`SELECT … FROM point`), which is the same table
    and the same unbounded scan. The fallback matches a bare `FROM <name>` /
    `JOIN <name>` against the census's own table names, so it cannot misfire on
    the tenant prologue's `pg_roles`/`pg_class`/`pg_namespace`; measured, it
    reddens a stray `SELECT SUM(1) FROM point` and leaves the tool green
    (#15279 review cycle 3 — the earlier "declared residual" claimed this
    fallback would misfire; it does not). It does NOT feed `_tables_named`,
    which counts what the census EMITS and must count each table once.
    """
    if _TABLE_READ_SQL.search(sql) is not None:
        return True
    table_only = _TABLE_ONLY_SQL(sql)               # `TABLE point` shorthand
    if table_only is not None and table_only.group(1).lower() in rtc._tables():
        return True
    #: …and FALL THROUGH otherwise: an unrelated `table <name>` token must not
    #: hide a bare read of a record table on the same statement (#15279 review
    #: cycle 7).
    if _HAS_FROM_SQL(sql) is None:
        return False
    return any(re.search(rf"\b{name}\b", sql, re.IGNORECASE) for name in rtc._tables())


def _assert_every_record_read_is_bounded(conns: list, expected_ms: int) -> None:
    """Every read of a record table is covered by a LIVE, NON-LEAKING bound.

    Called after EVERY measurement, not once: the test issues three runs (the
    default, an explicit `statement_timeout_ms`, and the CLI flag), and a run on
    the flag path is a run — a session-level bound on that path shipped green
    while this check was applied only to the first measurement (#15279 review
    cycle 2).

    Stated over the fake's MODEL (`bounded_seen`/`local_seen`) rather than over
    the SQL text: a text-approximated version of this invariant took six review
    rounds and was still one spelling away from a hole.
    """
    assert conns, "the census opened no connection — this pin would be vacuous"
    reads = 0
    for h in conns:
        assert (len(h.bounded_seen) == len(h.local_seen)
                == len(h.statements)), (
            "one bound sample per statement — the model and the statement list "
            f"must stay in step: {len(h.bounded_seen)} vs "
            f"{len(h.local_seen)} vs {len(h.statements)}")
        #: Only the statements THIS measurement appended: the fixture's handles
        #: accumulate across the test's three runs, and a read issued under the
        #: default bound is not evidence about the 1234 run (#15279 review cycle 6).
        for i in range(h.checked_through, len(h.statements)):
            sql = h.statements[i][0]
            if not _reads_record_table(sql):
                continue
            reads += 1
            assert h.bounded_seen[i], (
                "a record-table read ran UNBOUNDED — no live scan timeout "
                "covered it on this handle (an `autocommit` handle discards a "
                "transaction-local `set_config`, and a `rollback()`/`commit()` "
                f"ends it): {sql!r}")
            assert h.local_seen[i], (
                "a record-table read ran while a SESSION-level statement timeout "
                "was installed: session-level bounds are INADMISSIBLE on a pooled "
                "handle (one that happens to be reset on the normal path still "
                "leaks on every exceptional one) — only `set_config(..., true)` "
                f"is admissible: {sql!r}")
            #: ⛔ …and covered by the bound THIS RUN reports. A membership claim
            #: ("the default appears among the handle's bound statements") was
            #: satisfied by the first install while a SECOND install put 86400000 ms
            #: over every read: 44 passed with `--json` reporting 30000, and
            #: `origin/main`'s pin caught that mutant — coverage this diff had lost
            #: (#15279 review cycle 6).
            assert h.cover_ms[i] == expected_ms, (
                "a record-table read was covered by a DIFFERENT scan bound than "
                f"the one this run reports: {h.cover_ms[i]!r} ms covers it, "
                f"{expected_ms!r} ms was requested — a later install is the bound "
                f"that actually applies: {sql!r}")
        #: ⛔ …and no handle may be LEFT with a session-level timeout installed:
        #: its harm is the LEAK, not the coverage, so a pin that only grades
        #: reads cannot see it. Measured: a session-level bound set after the
        #: last count shipped green (#15279 review cycle 3).
        assert not h.unknown_bound, (
            "a bound statement carried a value this pin cannot read, so it cannot "
            "prove the record reads were bounded — refusing rather than blessing "
            "(add the unit, or spell the value this file understands)")
        h.checked_through = len(h.statements)
        assert not h.session_bound, (
            "a handle was left with a SESSION-level statement timeout installed: "
            "a pooled handle carries it to the next borrower — "
            "`set_config(..., true)` is the only admissible form "
            "(`record_writer.py:1675`)")
    assert reads, "no record-table read was issued — this pin would be vacuous"


def _tables_named(statements: list[str]) -> list[str]:
    """The record tables `statements` name, IN ORDER and WITH REPEATS.

    A list, not a set: `sorted()` of it is compared against `sorted(TABLES)`, so
    "eight statements, all counting `point`" reddens — and so does "each table
    once, one of them twice", which a set would collapse. Repeats are exactly
    what a duplicated count looks like, and the `raw`/`scoped` dicts are keyed by
    table, so a duplicate overwrites its own evidence instead of showing up in a
    total (#15271 review cycle 4).
    """
    names = [m.group(1).lower() for s in statements
             for m in _TABLE_READ_SQL.finditer(s)]
    if names:
        return names
    #: A census that emits BARE table names (resolved through the default
    #: `search_path`) is the same census: fall back to the name-keyed form so the
    #: per-table claim can still be checked instead of reporting `named []`
    #: (#15279 review cycle 4).
    return [n for s in statements for n in rtc._tables()
            if re.search(rf"\b{n}\b", s, re.IGNORECASE)]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

import record_tenant_count as rtc  # noqa: E402

ORG = "org_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
GRAPH = "g_2b7e4c9d1a6f8035"

#: The eight tables the fake answers for, chosen from the tool's own record of
#: the `#15170` measurement so a fake that special-cases a table name cannot pass
#: by accident: the FIVE the issue reported as `(0, 0)` (`point`, `graph_event`,
#: `session`, `source`, `relation`), the two it printed as a bare `0` without the
#: orgs pair (`object`, `subject`), and one it never queried at all
#: (`journal_event`) — a record table the census must still count.
#: Deliberately does NOT carry `record_cursor`: a subset that already held the
#: bookkeeping row could not show the `#15176` P1 shape (see
#: `test_a_cursor_row_alone_is_a_gap_not_a_present`).
TABLES = ("point", "graph_event", "session", "source", "relation",
          "object", "subject", "journal_event")


class _Cursor:
    """A cursor that records every statement and knows the two count shapes.

    `scoped_rows` is returned only for a query carrying the tenant filter —
    which is exactly the property under test: if the tool ever ran an unscoped
    `count(*)` and called it the population, `scoped` would come back 0 here.
    """

    def __init__(self, conn: _Conn) -> None:
        self._conn = conn

    def execute(self, sql: str, params=None):
        self._conn.statements.append((sql, params))
        #: The bound model, computed BEFORE this statement's own effect so a
        #: `set_config` never covers itself. The handle's MODE is part of the
        #: model rather than a second assertion beside it: a transaction-local
        #: `set_config` on an AUTOCOMMIT handle is discarded with that
        #: statement's own implicit transaction, so it covers nothing after it
        #: (#15196 review cycle 3). Reading the mode HERE — per statement — is
        #: what makes a tool that flipped it for the census and restored it
        #: before returning visible: the exit state is clean again, but every
        #: census read was unbounded, and the read is what is modelled (#15279
        #: review, F1 — the `#15276` this first said is the ISSUE, which carries
        #: no review comments).
        covered = self._conn.local_bound and not self._conn.autocommit
        self._conn.bounded_seen.append(covered or self._conn.session_bound)
        self._conn.cover_ms.append(
            self._conn.local_ms if covered else
            (self._conn.session_ms if self._conn.session_bound else None))
        self._conn.local_seen.append(covered and not self._conn.session_bound)
        self._conn._apply_bound(sql, params)

    def fetchone(self):
        sql, _params = self._conn.statements[-1]
        # The two scope prologue statements (`TENANT_GUC_SQL`, then the GUC
        # read-back + role posture in `TENANT_SCOPE_SQL`) are answered in their
        # real shapes, so `record_projection._apply_tenant_scope` runs against
        # this fake exactly as it runs against a connection — a fake that just
        # returned a count for everything would prove nothing about the scoping.
        if "set_config" in sql:
            return (ORG,)
        if "rolbypassrls" in sql or "pg_roles" in sql:
            return (ORG, self._conn.bypassing)   # (tenant read back, bypassing?)
        if "WHERE org_id = %s AND graph_id = %s" in sql:
            return (self._conn.scoped_for(sql),)
        return (self._conn.raw_rows,)


class _Conn:
    def __init__(self, *, scoped_rows: int = 0, raw_rows: int = 0,
                 scoped_by_table: dict[str, int] | None = None,
                 bypassing: bool | None = False) -> None:
        self.statements: list[tuple[str, object]] = []
        self.scoped_rows = scoped_rows
        self.raw_rows = raw_rows
        #: The role posture `_apply_tenant_scope` reads back. `False` is the one
        #: admissible answer; `True` is a bypassing role and `None` is an
        #: unreadable one, and both must be REFUSED rather than counted.
        self.bypassing = bypassing
        #: Per-table scoped counts. When set, it is the ONLY answer to a scoped
        #: count — a table absent from the dict counts 0. That is what lets a
        #: test put a row in `record_cursor` and nowhere else, which is the
        #: deployment shape the `#15176` P1 finding is about.
        self.scoped_by_table = dict(scoped_by_table or {})
        self.rolled_back = 0
        self.closed = 0
        #: `set_config(..., true)` bounds THIS transaction, so it covers a
        #: statement only while the handle is not autocommit. Nothing in the
        #: tool may flip it, and the BOUND MODEL reads it at every statement
        #: (`_Cursor.execute`), so a `conn.autocommit = True` on the measurement
        #: path goes red instead of silently unbounding the twelve unscoped
        #: counts before `scope_connection()`'s read-back refuses the scoped half
        #: (#15196 review cycle 3). The mode AT THE READ is what matters — a tool
        #: that flipped it for the census and restored it before returning leaves
        #: `autocommit is False` at exit, so the exit-state assertion alone is
        #: half a pin (#15279 review, F1).
        self.autocommit = False
        #: ── The BOUND MODEL (#15279 review cycle 2) ──────────────────────────
        #: Six review rounds established that every TEXT-level approximation of
        #: "this scan is bounded" was one spelling away from a hole — an
        #: autocommit handle, a session-level `SET`, `FROM ONLY (...)`, a `JOIN`,
        #: a quoted identifier, `count(1)`, a parametrised `set_config`. So the
        #: bound is no longer matched in the SQL: it is MODELLED here, the way the
        #: handle really behaves, and the assertions read the model.
        #:   * a transaction-local `set_config(..., true)` (or `SET LOCAL`) on a
        #:     NON-autocommit handle covers the statements after it until the
        #:     transaction ends;
        #:   * on an AUTOCOMMIT handle it is DISCARDED with that statement's own
        #:     implicit transaction, so it covers nothing;
        #:   * a session-level `SET`/`set_config(..., false)` DOES cover what
        #:     follows — it is a LEAK on a pooled handle, not a no-op.
        #: The transaction's SURVIVAL needs no separate counter either: the same
        #: model carries it — `rollback()`/`commit()` clear `local_bound`
        #: (`_end_transaction`), so a transaction end between the bound and the
        #: counts makes every read after it `bounded_seen=False`. A pin that read
        #: only the mode stayed green over both mutants (measured on #15206:
        #: moving `measure()`'s single tail `rollback()` to just after the
        #: `statement_timeout` set_config left all 35 tests green, and so did
        #: inserting a `commit()` there); `record_writer.py:1678-1681` states the
        #: same rule for the tenant GUC.
        self.session_bound = False
        self.local_bound = False
        #: The VALUE each bound carries. The read pin must know not only THAT a
        #: statement is covered but by WHAT: a claim that "the default appears
        #: somewhere on the handle" was satisfied by a first install while a second
        #: install put 86400000 ms over every read — 44 passed with `--json`
        #: reporting 30000 (#15279 review cycle 6; `origin/main`'s pin caught that
        #: mutant, so this was coverage the diff had lost).
        self.local_ms: int | None = None
        self.session_ms: int | None = None
        #: The value covering each executed statement — sampled beside
        #: `bounded_seen`, before the statement's own effect.
        self.cover_ms: list[int | None] = []
        #: How far the read pin has already checked this handle — the test issues
        #: three measurements on the same fixture, so each call must grade only the
        #: statements it added.
        self.checked_through = 0
        #: A bound statement whose value could not be read — never cleared, because
        #: a later readable bound cannot prove what the unreadable one did.
        self.unknown_bound = False
        #: Per executed statement (see `_Cursor.execute`): was a timeout COVERING
        #: this statement live, and was the covering timeout transaction-local
        #: (i.e. not a leak)? Both are computed BEFORE the statement's own effect,
        #: so a `set_config` never covers itself.
        self.bounded_seen: list[bool] = []
        self.local_seen: list[bool] = []

    def _apply_bound(self, sql: str, params) -> None:
        """Update the model for a statement that may install the scan bound."""
        kind, ms = _bound_effect(sql, params)
        if kind is None:
            return                    # not the bound, or unparseable — no change
        if kind == "end":
            self._end_transaction()
            return
        if kind == "unknown":
            #: A bound whose value this pin cannot read: the run is not PROVEN
            #: bounded, so the read pin refuses rather than blesses.
            self.unknown_bound = True
            return
        if kind == "clear":           # the ONLY place a removal is decided
            self.local_bound = False
            self.session_bound = False
            self.local_ms = None
            self.session_ms = None
        elif kind == "session":
            self.session_bound = True
            self.session_ms = ms
        elif self.autocommit:
            #: Discarded with this statement's own implicit transaction.
            #: (`local_bound` is deliberately left alone: an already-live local
            #: bound belongs to an earlier transaction that is still open.)
            return
        else:
            self.local_bound = True
            self.local_ms = ms

    def _end_transaction(self) -> None:
        #: A transaction END kills the LOCAL setting; a session-level one survives
        #: it (that is exactly what makes it a leak).
        self.local_bound = False

    def scoped_for(self, sql: str) -> int:
        """The scoped count for the table this statement names."""
        if not self.scoped_by_table:
            return self.scoped_rows
        #: …named through the SAME tolerant matcher the pins use: a fake that
        #: split on the literal `"FROM public."` answered 0 for every table when
        #: the tool emitted a quoted identifier, reddening seven tests for a
        #: semantically identical tool (#15279 review).
        named = _tables_named([sql])
        if not named:
            #: A bare-name statement (`FROM point`, resolved through the default
            #: `search_path`) is a shape `_reads_record_table` exists to cover, so
            #: the fake must be able to ANSWER it: `IndexError` here was reported
            #: as `the record could not be read` — a product-looking failure from
            #: the oracle (#15279 review cycle 4).
            named = [n for n in rtc._tables()
                     if re.search(rf"\b{n}\b", sql, re.IGNORECASE)]
            assert len(named) == 1, (
                "the fake was asked for a scoped count it cannot attribute to "
                f"exactly one record table: {named!r} in {sql!r}")
        return self.scoped_by_table.get(named[0], 0)

    def cursor(self):
        return _Cursor(self)

    def rollback(self) -> None:
        self.rolled_back += 1
        self._end_transaction()

    def commit(self) -> None:
        #: The OTHER transaction end. `record_writer`'s pooled handle forwards
        #: `commit` to the live connection (`record_writer.py:1543-1544`), so a
        #: `commit()` placed between the bound and the counts kills the
        #: transaction-local `set_config` exactly as a `rollback()` does — and a
        #: counter that only counted rollbacks could not see it (measured on
        #: #15206: inserting `conn.commit()` there left all 35 tests green).
        self._end_transaction()

    def close(self) -> None:
        self.closed += 1


@pytest.fixture
def armed(monkeypatch):
    """Arm the record without a DSN, and capture the connection the tool opens."""
    from tortoise import record_writer

    monkeypatch.setattr(record_writer, "record_dsn",
                        lambda *a, **k: "postgresql://app@db.example:5432/rec")
    #: `conns` exists from the start (empty), so a run that opened NO connection
    #: makes `assert conns` in `test_each_census_statement_is_bounded` report its
    #: own message instead of raising `KeyError` on an absent key (#15206 review).
    holder: dict = {"conns": []}

    def _connect(dsn, *, connect_timeout=None):
        holder["conn"] = _Conn(scoped_rows=holder.get("scoped_rows", 0),
                               raw_rows=holder.get("raw_rows", 0),
                               scoped_by_table=holder.get("scoped_by_table"),
                               bypassing=holder.get("bypassing", False))
        #: EVERY handle, not only the newest: the bound pin reads each handle's
        #: OWN statement/model samples, so a census that opened a SECOND handle
        #: and ran its twelve unscoped counts there would have those statements
        #: invisible to an assertion scoped to `holder["conn"]` alone — measured
        #: as a passing mutant (`raw` census on its own `autocommit = True`
        #: handle) in the #15206 review — in the shape where the second handle is
        #: opened BEFORE the primary, so `holder["conn"]` still ends on the
        #: bounded one; measured that way, this test's own assertions were GREEN on
        #: the pre-pin base (189d8831) and only the fold reddens them, which is the
        #: whole point of folding. Folding over all of them closes it.
        holder["conns"].append(holder["conn"])
        return holder["conn"]

    monkeypatch.setattr(record_writer, "_default_connect", _connect)
    return holder


def _run(holder, *, scoped_rows=0, raw_rows=0, graph_resident=None,
         scoped_by_table=None, bypassing=False, argv_extra=()):
    holder["scoped_rows"] = scoped_rows
    holder["raw_rows"] = raw_rows
    holder["scoped_by_table"] = scoped_by_table
    holder["bypassing"] = bypassing
    args = ["--org-id", ORG, "--graph-id", GRAPH, *argv_extra]
    if graph_resident is not None:
        args += ["--graph-resident", str(graph_resident)]
    return rtc.main(args)


def test_scoped_count_is_the_tenant_population(armed):
    """The count that answers the question filters on BOTH tenant halves."""
    armed["scoped_rows"] = 1
    result = rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    assert result["armed"] is True
    assert result["rows_scoped"] > 0, (
        "the fake answers `scoped_rows` ONLY for the filtered query, so a "
        "non-zero scoped total is itself the proof that every scoped "
        "statement carried the filter")
    # The positive total above is what proves the filter was carried; these two
    # pin WHICH statements ran and what they bound. (This test used to leave
    # `scoped_rows` at 0 while its comment claimed the non-zero total was the
    # proof — the assertions below did the work and the comment invited their
    # deletion. #15176 review P3.)
    #: The handle that COUNTED, not the newest one: a tool that opens a second
    #: handle after the census (a health probe, a diagnostics connection) made
    #: every one of these claims read the wrong handle and report `named []`
    #: (#15279 review cycle 8).
    _counting = [h for h in armed["conns"]
                 if any(_COUNTS_SQL(s) for s, _p in h.statements)]
    assert _counting, "no handle counted — these claims would be vacuous"
    scoped_stmts = [s for s, _ in _counting[0].statements
                    if "WHERE org_id = %s AND graph_id = %s" in s]
    #: The mirror of the raw claim: per TABLE, not per statement — the arity form
    #: of this pin refused a batched census and blessed eight counts of one table
    #: (#15271 review cycle 3). The list form (not a set) is what catches a table
    #: counted TWICE: `raw`/`scoped` are dicts keyed by table, so a duplicate
    #: overwrites its own evidence and no total moves (#15271 review cycle 4).
    assert sorted(_tables_named(scoped_stmts)) == sorted(TABLES), (
        "the scoped census must READ every table it reports on, once each: it "
        f"named {sorted(_tables_named(scoped_stmts))} for {sorted(TABLES)}")
    for sql, params in armed["conn"].statements:
        if "WHERE org_id" in sql:
            assert ORG in params and GRAPH in params, (
                "a tenant-filtered count must bind the tenant it reports on — "
                f"both ids, in any position (a batched census binds more): {params!r}")


def test_the_unscoped_count_is_taken_first_and_reported(armed, capsys):
    """The artifact is measured, not avoided — `raw 0 / scoped N` IS the demo.

    Dropping the raw read is the tempting simplification that would have made
    #15170 impossible to diagnose, so it is a falsifier, not a nicety.
    """
    armed["scoped_rows"] = 4
    armed["raw_rows"] = 0
    result = rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    assert result["rows_raw"] == 0
    assert result["rows_scoped"] == 4 * len(TABLES)
    assert result["rls_hid_rows"] is True

    # …and the raw read runs BEFORE the scope, or it is not the artifact.
    # ⚠️ The bound must be discriminating, which the old "first statement with
    # no `WHERE org_id`" form was NOT: the scope prologue (`set_config`, then
    # the GUC read-back/role posture) carries no `WHERE org_id` either, so a tool
    # that scoped FIRST still satisfied it. The claim is an ORDER between three
    # events, so it is asserted as one (#15176 review P2).
    _counting = [h for h in armed["conns"]
                 if any(_COUNTS_SQL(s) for s, _p in h.statements)]
    assert _counting, "no handle counted — these claims would be vacuous"
    stmts = [s for s, _ in _counting[0].statements]
    #: The SAME predicate the bound pin below uses, not a literal `"count(*)"`:
    #: a respelled raw count (`COUNT(*)`, `count(1)`) does not contain that
    #: literal, so it rode past this claim — measured on #15271: an unscoped
    #: `SELECT COUNT(*)` inserted AFTER `scope_connection()` left the suite
    #: green, while the lowercase spelling reddened it (#15271 review).
    raw_counts = [i for i, s in enumerate(stmts)
                  if _COUNTS_SQL(s) and "WHERE org_id = %s" not in s]
    scoped_counts = [i for i, s in enumerate(stmts)
                     if "WHERE org_id = %s AND graph_id = %s" in s]
    guc = [i for i, s in enumerate(stmts) if "app.current_org_id" in s]
    assert raw_counts, "the unscoped counts must run at all"
    #: ⛔ …and they must READ every table, not merely run once per table: a census
    #: that issues EIGHT statements counting `point` eight times reports that one
    #: table's number as the whole population and satisfied the arity form of this
    #: pin — measured green (#15271 review cycle 3). Keyed on the tables the
    #: statements NAME, so the claim is per-TABLE rather than per-statement and
    #: does not pin one-statement-per-table (#15256). ⚠️ Honest limit: the FAKE
    #: still answers a statement with ONE scalar (`_Cursor.fetchone`), so a batched
    #: census would be mangled by the oracle before this assertion saw it — the
    #: count claim blesses batching, the fake does not yet serve it (#15279 review
    #: cycle 5).
    assert guc, "the scope must be installed"
    assert max(raw_counts) < min(guc), (
        "every unscoped count must run BEFORE scope_connection() installs the "
        "GUC, or the raw number is already scoped and proves nothing")
    _raw_tables = _tables_named([stmts[i] for i in raw_counts])
    assert sorted(_raw_tables) == sorted(TABLES), (
        "the unscoped census must READ every table it reports on, once each: it "
        f"named {sorted(_raw_tables)} for {sorted(TABLES)} — one table's number "
        "repeated across the population is not a census, and a table counted "
        "twice is the worst scan of the census spent twice")
    assert min(guc) < min(scoped_counts), (
        "no scoped count may run before the GUC is installed")

    # The clause that makes the artifact LEGIBLE on the text surface. It had no
    # assertion — `rls_hid_rows` was checked as a DICT field and never as the
    # sentence a human reads, so the branch could be deleted or hardcoded True
    # with the suite green (#15176 review P2).
    rc = _run(armed, scoped_rows=4, raw_rows=0, graph_resident=120)
    assert rc == rtc.EXIT_OK
    text = capsys.readouterr().out
    assert "IS the #15170 artifact" in text, text

    # …and it is CONDITIONAL on the two counts actually disagreeing, or it is a
    # constant string that says nothing about this run.
    rc = _run(armed, scoped_rows=4, raw_rows=4, graph_resident=120)
    assert rc == rtc.EXIT_OK
    text = capsys.readouterr().out
    assert "IS the #15170 artifact" not in text, text


def test_an_empty_record_with_graph_residency_is_a_gap(armed):
    """The state #15170 thought the deployment was in: reachable, and exit 3."""
    rc = _run(armed, scoped_rows=0, graph_resident=120,
              argv_extra=("--json",))
    assert rc == rtc.EXIT_GAP


def test_an_empty_record_without_residency_is_unjudged_not_healthy(armed):
    """A count is a fact about one store. Emptiness is a fact about two.

    ⛔ UNJUDGED has its OWN exit code (5), never 0: exit 0 must mean "measured and
    present", or a shell consumer of the documented `if …; then evict; fi` shape
    arms irreversible deletion on a state nobody measured — #15170's own collapse,
    moved from the count to the exit status (#15176 review P2).
    """
    rc = _run(armed, scoped_rows=0, graph_resident=None, argv_extra=("--json",))
    assert rc == rtc.EXIT_UNJUDGED
    assert rc != rtc.EXIT_OK, "an unmeasured state may never look present"
    assert rtc.verdict_for(
        {"verdict": None, "rows_data_scoped": 0}, None) == \
        rtc.VERDICT_EMPTY_UNJUDGED


# ── the UNJUDGED branch's two claims, as FUNCTIONS ───────────────────────────
# ⛔ They are functions because a guard inlined in an assertion is UNFALSIFIABLE
# when its own input never matches: rounds 10-13 each fixed the guard logic and
# each left it deletable with the suite green, because the live render contains
# neither an unnegated "the graph holds no node" nor a "node count" in the
# leading clause. Callers below assert BOTH directions explicitly. This is the
# same treatment `_tag_claim` gets, one function up.
_NEGATION_BEFORE = re.compile(
    r"(?:is not|isn't|does not mean|never)\b"
    # ⛔ The ORDINARY coordinators are in this list because round 14 measured that
    # "… is not 0 nodes, AND the graph holds no node" — the round-9 P1 falsehood,
    # joined by a conjunction — was spared without them.
    r"(?:(?!\b(?:but|yet|however|so|therefore|thus|and|while|whereas|"
    r"although|though|plus)\b)[^.;]){0,40}$")
# A negation may also govern from AFTER the claim ("… cannot be concluded"), which
# is why an adversative alone is not enough to condemn it (#15208 round 13) — but
# only inside the SAME sentence: round 14 measured that a raw 60-char slice let
# "the graph holds no node. This cannot happen." through.
_NEGATION_AFTER = re.compile(
    r"\b(?:cannot|can't|could not|may not|is not something)\b")
_NO_NODE_CLAIM = re.compile(
    r"the graph (?:holds|has|files) no (?:node|identity rows?)\b", re.IGNORECASE)
_NODE_COUNT = re.compile(r"\bnode[ -]counts?\b", re.IGNORECASE)
# ⛔ `(?!\s+mind\b)`: a bare forbidding word in the clause is not a forbiddance
# of the operand — "NEVER mind the identity rows, supply the six-label node count"
# blessed the mention and reached the render as a prescription (measured, round 14).
_FORBIDS = re.compile(
    r"\b(?:not|never|rather than|instead of)\b(?!\s+mind\b)[^.;]{0,60}$")


def _no_node_claims(text: str) -> list[str]:
    """`the graph holds no node` claims that NOTHING in the sentence negates."""
    return [m.group(0) for m in _NO_NODE_CLAIM.finditer(text)
            if not (_NEGATION_BEFORE.search(text[:m.start()])
                    # the same SENTENCE only — a later sentence's negation is
                    # about something else (#15208 round 14)
                    or _NEGATION_AFTER.search(
                        text[m.end():].split(". ", 1)[0]))]


def _unforbidden_node_count_mentions(text: str) -> list[str]:
    """`node count` mentions in *text* that are not FORBIDDEN where they stand.

    A 60-character clause window, not 20: "not the graph's six-label node count"
    is 23 chars and a forbidding gloss must pass (#15208 round 13). A prescriptive
    "just take the graph's six-label node count" still has no forbidding word.
    """
    return [text[max(0, m.start() - 70):m.end() + 20]
            for m in _NODE_COUNT.finditer(text)
            if not _FORBIDS.search(text[:m.start()].lower())]


def test_unjudged_text_matches_whether_a_residency_was_given(armed, capsys):
    """`--graph-resident 0` must not be told that no residency was given.

    The parenthetical used to say "no --graph-resident given" unconditionally, so
    once the resident count was echoed on the line above, `--graph-resident 0`
    printed `graph resident: 0` and then claimed none was supplied — the tool's
    own output contradicting itself in a reachable state (#15176 review round 4).
    """
    rc = _run(armed, scoped_rows=0, graph_resident=0)
    assert rc == rtc.EXIT_UNJUDGED
    text = capsys.readouterr().out
    assert "graph resident: 0" in text, text
    assert "no --graph-resident given" not in text, (
        "a residency WAS given; the output may not say otherwise", text)
    # …and the replacement sentence must actually be there. Asserting only the
    # ABSENCE above lets the whole else-branch be deleted and stay green.
    #
    # ⛔ It must not turn the supplied IDENTITY-ROW figure into a claim about
    # NODES: the branch says "the graph holds no node for this tenant either"
    # from `resident == 0`, but a graph of `:Tag` nodes (no `tag` table in
    # `NODE_TABLES`) or `:GraphEvent` nodes has nodes and still files no identity
    # row (`record_projection.py:5579-5581`, `event_record.py:36-38`) — the same
    # one-figure-two-units error this PR fixed on the counts line, on the one
    # branch it did not touch (#15208 review round 9, P1).
    #
    # A PHRASE deny, not a polarity-blind one: the caution this branch must carry
    # is itself "... does not mean the graph holds no node", so banning the words
    # wherever they appear red the true sentence that fixes the defect
    # (#15208 review round 10). Only an UNNEGATED claim is graded.
    # The negation must GOVERN the claim (round 11 measured that a 40-char window
    # blessed "0 identity rows is not 0 nodes, yet the graph holds no node").
    assert not _no_node_claims(text), (
        "0 identity rows is not 0 nodes; the branch may not claim the graph "
        "holds no node", _no_node_claims(text), text)
    # ⛔ …and the predicate is exercised in BOTH directions, on text shaped like
    # its own inputs, so deleting or neutering it reds (rounds 10-13 each moved
    # this logic and each left it deletable — measured, no live render contains a
    # match at all):
    assert not _no_node_claims(
        "0 identity rows does not mean 0 nodes: the graph holds no node cannot "
        "be read off it"), "a GOVERNING negation must spare the claim"
    assert not _no_node_claims(
        "a `:Tag` files no row, but the graph holds no node cannot be concluded"), (
        "a negation AFTER the claim must spare it too — the adversative alone "
        "is not a take-back (#15208 review round 13)")
    for _conj in ("yet", "and", "while", "although"):
        assert _no_node_claims(
            f"0 identity rows is not 0 nodes, {_conj} the graph holds no node"), (
            f"an UNNEGATED claim joined by {_conj!r} must be flagged — the "
            f"round-11 defect in its ordinary-coordinator form")
    assert _no_node_claims("The graph holds no node"), (
        "a sentence-initial claim must be flagged (the pattern is IGNORECASE)")
    assert _no_node_claims("the graph holds no node. This cannot happen."), (
        "a negation in the NEXT sentence must not spare the claim")
    # …the LEADING clause must name what was actually supplied. `"identity-row
    # figure"` occurs again in the trailing caution, so asserting it anywhere let
    # "the graph's node count supplied is 0" — the defect this commit removes —
    # pass (#15208 review round 10).
    # Between the parenthetical's `(` and the caution, NOT `text.split("\u26a0")[0]`
    # — the FIRST warning glyph is the bookkeeping one, so on a record holding a
    # cursor row the split cuts the leading clause off entirely, and the pin would
    # red a correct render (#15208 review round 11).
    at = text.index("0 identity rows")     # the phrase the caution pin requires,
                                            # not a glyph+space+literal (`⚠️  Note: …`
                                            # made the old anchor raise ValueError)
    lead = text[text.rindex("(", 0, at) + 1:at]
    assert re.search(r"identity[- ]rows?\b", lead), (
        "the branch must name the supplied figure in the RECORD's unit", lead)
    # A deny beside the affirm, PER MENTION and negation-guarded: the failure is
    # calling the supplied figure a node count, and an honest gloss ("(an
    # identity-row count, not a node count)") does the opposite — it red a blanket
    # substring deny (#15208 review round 12).
    assert not _unforbidden_node_count_mentions(lead), (
        "the leading clause may not call the supplied figure a node count", lead)
    # …both directions, for the same reason as above:
    assert not _unforbidden_node_count_mentions(
        "the identity-row figure is 0 (an identity-row count, not a node count)"), (
        "a forbidding gloss must pass")
    assert _unforbidden_node_count_mentions(
        "the graph's node count supplied is 0"), (
        "an unqualified node count in the leading clause must be flagged")
    assert _unforbidden_node_count_mentions(
        "Never mind the identity rows, supply the six-label node count"), (
        "an idiom carrying a forbidding word blesses nothing")
    assert _unforbidden_node_count_mentions(
        "its six-label Node count is the same operand"), (
        "the mention pattern must be case-insensitive")
    # …and the caution must state that the two zeroes differ, in either direction.
    # Either spelling of the same true statement: "0 identity rows is not 0
    # nodes" or "0 identity rows does not mean the graph holds no node". Pinning
    # only the first red the second (measured, round 10) — the pin/deny pair must
    # not disagree about what a correct caution looks like.
    assert re.search(
            r"0 identity rows\b[^.]{0,40}\b(?:is not|isn't|does not mean)\b"
            r"[^.]{0,24}\b(?:0 nodes|no nodes?)", text.lower()), (
        "it must warn that 0 identity rows is not 0 nodes, since that is the "
        "reading that silences a shortfall", text)

    # …and the no-residency message must still appear when it is true.
    rc = _run(armed, scoped_rows=0)
    assert rc == rtc.EXIT_UNJUDGED
    text = capsys.readouterr().out
    assert "no --graph-resident given" in text, text
    # ⛔ AND IT MUST NOT HAND BACK THE FORBIDDEN OPERAND. Round 7 measured that
    # this hint said "Re-run with the graph's node count for this tenant" while
    # the help 450 lines above says a count of nodes "IS NOT that number" — a
    # node count understates (a bare `:Document` scores 0), so following the hint
    # later silences the shortfall warning. A deny, because no correct hint tells
    # the operator to supply a node count.
    assert "node count for this tenant" not in text, (
        "the UNJUDGED hint prescribes a node count, the under-count operand",
        text)
    # A WORD, not a spelled sentence and not one hyphenation: `"IDENTITY-ROW
    # count"` red a case-only re-cut (round 8), and `"identity-row"` still red the
    # honest "the graph's identity rows on the six recorded labels" — the exact
    # wording the render line and the FLOOR warning print (#15208 review round 9).
    # `identity[- ]rows?\b` accepts every form this file actually uses.
    #
    # ⛔ SCOPED TO THE HINT, not to `text`. The counts line already prints
    # "identity rows", so grading the whole render let the hint be rewritten to
    # "Re-run with the graph's six-label node count" — the operand the help calls
    # "⛔ NOT THAT NUMBER" — and stay green (measured, #15208 review round 11).
    hint = text[text.index("no --graph-resident given"):]
    assert re.search(r"identity[- ]rows?\b", hint.lower()), (
        "the hint must name the operand on the record's axis (identity rows), not "
        "a node count", hint)
    # …the qualifier: a six-label node count understates, an ALL-labels one can
    # overstate (`tools/record_tenant_count.py:360-361`,
    # `docs/evidence/15170-record-not-empty/README.md:354`), so "not a node count"
    # without the label set names a direction that is only right half the time
    # (#15208 review round 10).
    # Either wording of the qualifier the tool itself uses (`--graph-resident`'s
    # help says "the six recorded labels"; the warning says "six-label"). ⛔ The
    # mention itself must still be a FORBIDDING one — "a node count restricted to
    # those six labels does understate" describes it and is refused by the
    # per-mention arm above, deliberately: a hint that names the operand without
    # forbidding it is read as an instruction, which is the round-7 defect.
    assert re.search(r"\bsix[- ](?:labels?|label|recorded)\b", hint), (
        "the hint must scope the node-count comparison to the six labels", hint)
    # …and it may not PRESCRIBE the operand it warns about, in any phrasing: the
    # round-7 defect returned green under the "for this tenant" deny above.
    # …PER MENTION and clause-scoped: every "node count" in the hint must be
    # FORBIDDEN where it stands. Two measured failures shaped this — an honest
    # "… NOT a node count" red an unguarded proximity arm, while "… just take the
    # graph's six-label node count" PRESCRIBED it through a "re-run with" window —
    # and round 13 measured that a 20-char forbidding window rejects an honest
    # "not the graph's six-label node count" (23 chars), which is why the helper's
    # window is a 60-char CLAUSE.
    assert not _unforbidden_node_count_mentions(hint), (
        "the hint may not tell the operator to SUPPLY a node count; every "
        "mention must be a forbidding one ('not a six-label node count')", hint)
    assert _unforbidden_node_count_mentions(
        "… or just take the graph's six-label node count, to get RECORD-GAP"), (
        "a prescribing mention must be flagged — the round-11 defect")


def test_rows_present_is_present_even_when_the_graph_is_empty():
    """A populated record is never a gap, whatever the graph holds."""
    assert rtc.verdict_for({"verdict": None, "rows_data_scoped": 3}, 0) == \
        rtc.VERDICT_PRESENT
    assert rtc.verdict_for({"verdict": None, "rows_data_scoped": 3}, 999) == \
        rtc.VERDICT_PRESENT


def test_an_empty_graph_and_empty_record_is_not_a_gap(armed):
    """No rows anywhere is a coherent pair, not a divergence."""
    assert rtc.verdict_for({"verdict": None, "rows_data_scoped": 0}, 0) == \
        rtc.VERDICT_EMPTY_UNJUDGED


def test_a_cursor_row_alone_is_a_gap_not_a_present(armed):
    """⚠️ The `#15176` P1 falsifier: RECORD-GAP must be REACHABLE.

    `THE_RECORD_TABLES` includes `record_cursor` — the allocator's own row,
    present for every graph that is seeded or allocating, which on the
    deployment this tool is for (`TORTOISE_RECORD_ALLOCATE=1`, writes applying)
    means it is ALWAYS there. A verdict that answered `RECORD-PRESENT` on
    `rows_scoped > 0` therefore answered PRESENT over a record with every node
    table empty, making `RECORD-GAP` unreachable for exactly the population the
    tool exists to check — and that verdict is `#13989`'s eviction precondition,
    a guard on irreversible deletion.

    This test seeds the cursor and NOTHING else. It fails on any implementation
    that decides PRESENT from the whole census.
    """
    armed["scoped_by_table"] = {"record_cursor": 1}
    result = rtc.measure(org_id=ORG, graph_id=GRAPH)
    assert result["tables"]["record_cursor"] == 1
    assert result["rows_scoped"] == 1, "the census counts the cursor row"
    assert result["rows_data_scoped"] == 0, (
        "the DECISIVE reading must not count the allocator's bookkeeping row")
    assert "record_cursor" not in result["data_tables"]

    rc = _run(armed, scoped_by_table={"record_cursor": 1}, graph_resident=120,
              argv_extra=("--json",))
    assert rc == rtc.EXIT_GAP, (
        "a cursor row over empty data tables is a RECORD-GAP, not a PRESENT — "
        "it must never satisfy an eviction precondition")


def test_data_rows_alone_still_read_present(armed):
    """The conservative reading must not be so narrow that it cannot say yes."""
    rc = _run(armed, scoped_by_table={"point": 1, "record_cursor": 1},
              graph_resident=120, argv_extra=("--json",))
    assert rc == rtc.EXIT_OK


def test_an_undeclared_table_is_refused_before_any_sql(armed):
    """`measure(tables=...)` may never interpolate an undeclared identifier.

    The table name is f-string'd into the statement, so the only thing keeping
    that safe is that the names come from `THE_RECORD_TABLES`. `tables` is a
    public parameter whose current caller happens not to plumb user input, which
    is not a guarantee — the next caller that reads a config file would inherit
    identifier injection (#15176 review P3).
    """
    with pytest.raises(ValueError):
        rtc.measure(org_id=ORG, graph_id=GRAPH,
                    tables=("point; DROP TABLE point",))
    assert "conn" not in armed, (
        "the refusal must happen before a connection is opened")


def test_a_missing_driver_is_unreadable_not_usage(monkeypatch):
    """No Postgres driver ⇒ exit 1 (could not read), never 2 (usage).

    `record_writer._default_connect` raises `RecordWriteError` when the driver
    is absent, and every `RecordWriteError` used to map to EXIT_USAGE — so a
    host without the `postgres` extra reported a bad INVOCATION for a correct
    one (#15176 review P3).
    """
    from tortoise import record_writer

    monkeypatch.setattr(record_writer, "record_dsn",
                        lambda *a, **k: "postgresql://app@db.example:5432/rec")

    def _no_driver(dsn, *, connect_timeout=None):
        raise record_writer.RecordWriteError(
            "the record is armed but no Postgres driver is installed")

    monkeypatch.setattr(record_writer, "_default_connect", _no_driver)
    assert rtc.main(["--org-id", ORG, "--graph-id", GRAPH]) == rtc.EXIT_ERROR


def test_a_malformed_dsn_is_a_usage_error(monkeypatch):
    """A DSN the seam REFUSES is a fact about the invocation — exit 2."""
    from tortoise import record_writer

    def _bad(*a, **k):
        raise record_writer.RecordWriteError("the record DSN names no host")

    monkeypatch.setattr(record_writer, "record_dsn", _bad)
    assert rtc.main(["--org-id", ORG, "--graph-id", GRAPH]) == rtc.EXIT_USAGE


def test_a_shortfall_against_the_graph_resident_is_printed(armed, capsys):
    """PRESENT is a FLOOR — so the shortfall must be SHOWN, not implied.

    `RECORD-PRESENT` says "at least one data row", which a 10,000-node graph
    whose record kept one `point` row satisfies. §6 makes that verdict an
    eviction precondition on irreversible deletion, so the gap between the data
    rows and the graph's resident nodes has to be visible on the surface a human
    reads — otherwise the only place the comparison exists is `--json`
    (#15176 review rounds 2 and 3).
    """
    rc = _run(armed, scoped_by_table={"point": 1, "node_identity": 1},
              graph_resident=10)
    assert rc == rtc.EXIT_OK
    text = capsys.readouterr().out
    assert rtc.VERDICT_PRESENT in text, text
    assert "FLOOR" in text, (
        "a record holding fewer nodes than the graph has must warn", text)

    # …and the warning must NOT fire when there is no shortfall, or it becomes
    # noise nobody reads.
    rc = _run(armed, scoped_by_table={"point": 1, "node_identity": 1},
              graph_resident=1)
    assert rc == rtc.EXIT_OK
    text = capsys.readouterr().out
    assert "graph resident: 1" in text, (
        "the resident count must be on the always-on line, not only in a "
        "warning — an eviction lane has to see what `data rows` is compared "
        "against", text)
    assert "FLOOR" not in text, text


def test_unarmed_is_a_named_state_with_its_own_exit(monkeypatch):
    """No DSN must never be reported as a zero-row record."""
    from tortoise import record_writer

    monkeypatch.setattr(record_writer, "record_dsn", lambda *a, **k: None)
    result = rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    assert result["verdict"] == rtc.VERDICT_NOT_ARMED
    assert result["armed"] is False
    assert "tables" in result and result["tables"] == {}
    assert rtc.main(["--org-id", ORG, "--graph-id", GRAPH]) == rtc.EXIT_NOT_ARMED


def test_a_half_tenant_is_usage_error_not_an_unscoped_count(armed):
    """The tool has no 'all orgs' mode: an empty half must refuse, not widen."""
    assert rtc.main(["--org-id", "", "--graph-id", GRAPH]) == rtc.EXIT_USAGE
    assert rtc.main(["--org-id", ORG, "--graph-id", "   "]) == rtc.EXIT_USAGE
    assert "conn" not in armed, "a refused half must not open a connection"


def test_a_negative_residency_is_a_usage_error(armed, capsys):
    """`-5` must not become an honest-looking non-verdict (#15176 review, P3).

    Without the type check, a negative count flows into `verdict_for` as "the
    graph has no rows" and is reported `EMPTY-SCOPE-UNJUDGED`/exit 0 — a nonsense
    residency filed as an honest non-verdict, in a tool whose thesis is "never
    turn a not-measured into a zero".
    """
    import pytest

    with pytest.raises(SystemExit) as exc:
        rtc.main(["--org-id", ORG, "--graph-id", GRAPH,
                  "--graph-resident", "-5"])
    assert exc.value.code == rtc.EXIT_USAGE
    assert "conn" not in armed, "a refused residency must not open a connection"
    # …and the message names the RECORD's unit: the ONLY printed error path for
    # this flag said "is not a node count" while `--help` says a count of nodes
    # "IS NOT that number" — the surface an operator hits while getting the flag
    # wrong (#15208 review round 8, P3).
    err = capsys.readouterr().err       # argparse writes the message to stderr
    assert "identity-row count" in err, err
    # 0 stays legal: an empty graph is a coherent pair, not a usage error.
    assert rtc.main(["--org-id", ORG, "--graph-id", GRAPH,
                     "--graph-resident", "0"]) == rtc.EXIT_UNJUDGED


def test_a_negative_connect_timeout_is_a_usage_error(armed):
    """`-5` must not silently REMOVE the connect bound (#15208 review, F4).

    libpq's own reference (PostgreSQL 16, `libpq-connect.html`, ``connect_timeout``)
    says *"Zero, negative, or not specified means wait indefinitely"*, so a
    negative is not an error the driver reports — it is the bound switched off
    with nothing on any surface saying so. `type=int` let it through, and the
    door passes it on (`record_writer.py:1157-1158`,
    `connect_timeout or CONNECT_TIMEOUT_SECONDS`: a negative is TRUTHY), so a
    run could wait forever on a connect while the tool's own doctrine says no
    bound may be removed without saying so. `0` stays legal: it is falsey
    there, so it selects the default BOUND rather than removing one — which is
    what makes this the same shape as the `--statement-timeout 0` pair, not a
    copy of it.
    """
    with pytest.raises(SystemExit) as exc:
        rtc.main(["--org-id", ORG, "--graph-id", GRAPH,
                  "--connect-timeout", "-5"])
    assert exc.value.code == rtc.EXIT_USAGE, (
        "a negative connect timeout must be a usage error; libpq reads it as "
        "'wait indefinitely', which removes the bound instead of setting it")
    assert "conn" not in armed, "a refused connect bound must not open a connection"
    # The shared core IS the parser on both flags, so the sibling's refusal is
    # the same mechanism — the "one core" claim F4 falsified is now executable.
    assert rtc._non_negative_seconds("0") == 0, (
        "`0` must stay legal: the door treats it as unset and applies the "
        "default bound, so refusing it would refuse a coherent invocation")
    with pytest.raises(SystemExit):
        rtc.main(["--org-id", ORG, "--graph-id", GRAPH,
                  "--connect-timeout", "soon"])


def test_the_bookkeeping_warning_never_contradicts_a_present_verdict(armed, capsys):
    """The warning is a REASON for a non-present verdict, never a footnote to a
    present one.

    It briefly printed beside `RECORD-PRESENT` (one data row + any journal row
    was enough — i.e. every healthy, actively-written tenant), saying rows "do
    not satisfy RECORD-PRESENT" one line under a verdict that said they did.
    That is the self-contradiction class this PR fixed for the EMPTY-SCOPE
    parenthetical, reintroduced in a new branch (#15176 review P1).
    """
    rc = _run(armed,
              scoped_by_table={"point": 1, "node_identity": 1,
                               "journal_event": 5},
              graph_resident=1)
    assert rc == rtc.EXIT_OK
    text = capsys.readouterr().out
    assert rtc.VERDICT_PRESENT in text
    assert "cannot satisfy RECORD-PRESENT" not in text, (
        "a PRESENT verdict may not be followed by a line denying it", text)

    # …and it MUST still appear where it IS the reason, or the exclusion above
    # could be satisfied by deleting the branch.
    rc = _run(armed, scoped_by_table={"record_cursor": 1, "journal_event": 2},
              graph_resident=10)
    assert rc == rtc.EXIT_GAP
    text = capsys.readouterr().out
    assert "cannot satisfy RECORD-PRESENT" in text, text


def test_the_floor_warning_compares_NODES_not_a_row_sum(armed, capsys):
    """The comparison is on identity ROWS, never on a row SUM of data tables.

    The first version compared the SUM of eight data tables (≈ 2×nodes + edges)
    against the resident count, so a record missing two thirds of its nodes still
    satisfied `sum >= resident` and printed no warning — an inert warning in the
    dangerous direction, on an eviction gate (#15176 review P2).
    """
    # 100 nodes recorded, 100 points, 100 identity rows, 100 edges: the row SUM
    # (300) equals the resident count, but 200 of 300 nodes are MISSING.
    rc = _run(armed,
              scoped_by_table={"node_identity": 100, "point": 100,
                               "relation": 100},
              graph_resident=300)
    assert rc == rtc.EXIT_OK
    text = capsys.readouterr().out
    assert "identity rows (100)" in text and "FLOOR" in text, (
        "the comparison must be on the record's identity ROWS, or it cannot see "
        "a 2/3 shortfall", text)

    # …and a complete record must not warn.
    rc = _run(armed, scoped_by_table={"node_identity": 300, "point": 300,
                                     "relation": 900},
              graph_resident=300)
    assert rc == rtc.EXIT_OK
    text = capsys.readouterr().out
    assert "FLOOR" not in text, text

    # ⚠️ `node rows` must be sourced from `node_identity` SPECIFICALLY, and with
    # the two tables diverging, or a point-sourced count satisfies every
    # assertion above: the two cases above deliberately keep `point` ==
    # `node_identity`, which cannot tell them apart. Here the record holds 10
    # node identities and ONE point beside a 5-node graph — not short, so no
    # warning; a `point`-sourced reading would print `node rows: 1` and fire one
    # (#15196 review cycle 2, measured: the mutation left 26 passed).
    rc = _run(armed, scoped_by_table={"node_identity": 10, "point": 1},
              graph_resident=5)
    assert rc == rtc.EXIT_OK
    text = capsys.readouterr().out
    assert "identity rows: 10" in text, text
    assert "FLOOR" not in text, (
        "10 node identities beside a 5-node graph is not a shortfall; a "
        "point-sourced count would have said it was", text)


def test_data_tables_is_the_declaration_not_a_hand_kept_list():
    """`_data_tables()` must derive from `NODE_TABLES`, not restate it.

    Nothing pinned this: an implementation returning only `("point",)` would
    have left every test green while quietly narrowing a deletion guard.
    """
    from tortoise.record_projection import NODE_TABLES, THE_RECORD_TABLES

    data = rtc._data_tables()
    assert set(data) == {"node_identity", "relation", *NODE_TABLES}
    assert set(data) <= set(THE_RECORD_TABLES), (
        "every decisive table must be a real record table")
    for excluded in ("record_cursor", "journal_event", "graph_event",
                     "session_narrative"):
        assert excluded not in data, (
            f"{excluded} is not node data and may not satisfy PRESENT")


def test_each_census_statement_is_bounded(armed):
    """The connect bound does not bound a scan — the statement must be bounded.

    Twelve `count(*)` scans (twelve more unscoped) ran unbounded inside one
    transaction; on the hosted record the unscoped `journal_event` count is an
    all-tenants sequential scan. Every sibling record reader bounds its own
    statement (#15176 review P2).
    """
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    # ⛔ The handle set FIRST, before any `armed["conn"]` subscript: `conns` is
    # seeded empty by the fixture, so a run that opened no connection reports
    # THIS message instead of dying on `KeyError: 'conn'` two lines later (#15206
    # review — the guard was unreachable while the appending call created the key).
    conns = armed["conns"]
    assert conns, "the census opened no connection — this assertion would be vacuous"
    # ⛔ The CENTRAL pin — stated over the READS on EVERY handle, not over the
    # count shape and not only on `armed["conn"]`: a pin keyed on the count
    # function cannot see an unrelated scan, and a handle opened earlier stays
    # invisible to a check that reads only the newest one. Measured, each GREEN
    # before this pin: a stray handle's unbounded `count(*)` (#15206), a stray
    # handle's `SUM(1)`/`SELECT *` (#15271), `FROM ONLY (public.point)` and
    # `JOIN public.point` (#15279 review cycle 1), a bound installed while
    # `autocommit` was True
    # and therefore discarded, a session-level `SET` (it covers, but LEAKS on a
    # pooled handle), and a `rollback()`/`commit()` between the bound and the read.
    #: The invariant is read off the fake's bound MODEL (`bounded_seen` /
    #: `local_seen`) instead of being matched in the SQL text: six review rounds
    #: showed every text approximation was one spelling away from the next hole
    #: (#15279 review cycle 2). A handle that reads NO record table (`SELECT 1`
    #: health check) needs no bound and stays blessed — opened BEFORE the census
    #: handle, since several assertions below read the fixture's newest handle,
    #: `armed["conn"]`.
    #: A read made unqualified by `SET search_path TO public` (`SELECT … FROM
    #: point`) is covered as well, through `_reads_record_table`'s name-keyed
    #: fallback — measured: it misfires on nothing (the tenant prologue's
    #: unqualified tables are `pg_roles`/`pg_class`/`pg_namespace`).
    _assert_every_record_read_is_bounded(conns, rtc.DEFAULT_STATEMENT_TIMEOUT_MS)
    counting = [h for h in conns if any(_COUNTS_SQL(s) for s, _p in h.statements)]
    assert counting, "no handle issued a count — the bound assertions would be vacuous"
    #: Boundedness, transaction-locality, the transaction's survival and the
    #: VALUE all live in `_assert_every_record_read_is_bounded` now — and the value
    #: is asserted as the one that COVERS each read, which is strictly stronger than
    #: "the value appears among the handle's statements": a second install of
    #: 86400000 ms satisfied every membership form while it covered all 24 counts
    #: (#15279 review cycle 6 — `origin/main`'s pin caught that mutant).
    # …and the PRECONDITION that makes `true` cover the census: on an autocommit
    # handle it bounds NOTHING (its own implicit transaction ends with the
    # statement, so the setting is discarded with it — `record_writer.py:1678-1681`
    # and `_apply_tenant_scope`'s docstring state the same rule), so the twelve
    # UNSCOPED counts (the `raw = {...}` comprehension runs them before the
    # scope is installed) run
    # unbounded and the scoped half
    # is then refused by the GUC read-back
    # (`record_projection._apply_tenant_scope`). Pinning the SQL spelling alone
    # left `conn.autocommit = True` on the measurement path green (measured,
    # #15196 review cycle 3), and pinning only the flag AT EXIT is half a pin:
    # a tool that set it for the census and restored it before returning still
    # passes. So the property is asserted over EVERY statement the run issued —
    # and over EVERY HANDLE it issued them on. The fold is load-bearing, measured
    # at the commit that introduced it (`18e4d5ed`): with a stray
    # `autocommit = True` handle opened FIRST (so `holder["conn"]` still ends on
    # the bounded one) the pin reddens, and reverting the fold to
    # `conns = [armed["conn"]]` turns it green again — the pre-fold pin cannot
    # see the stray handle at all.
    #: …and the handle is left in a state the pool can reuse. The mode AT EACH
    #: READ is the model's job — an autocommit handle discards a
    #: transaction-local `set_config`, so its reads are `bounded_seen=False` and
    #: the pin above fires; THIS is the exit state, which a tool that flipped the
    #: mode for the census and restored it before returning satisfies (and which
    #: the model therefore does not speak to — `_park_connection` normalises on
    #: release, `record_writer.py:1714-1718`).
    assert all(c.autocommit is False for c in counting), (
        "the measurement must not leave (or put) a counting handle in autocommit mode")
    # ⛔ The transaction the bound lives in must still be OPEN when the counts run.
    # That IS the model's `bounded_seen` (`covered = local_bound and not autocommit`
    # — and a `rollback()`/`commit()` clears `local_bound`, so the read that follows
    # is unbounded). `local_seen` is the LOCALITY half; it is not what carries
    # survival (#15279 review 9).
    # The former per-handle `bound_at` integer comparison was a SECOND definition
    # of the same rule and is gone rather than kept as an assertion that can no
    # longer fire (#15279 review cycle 2).
    # ⚠️ …and the bound must be CONFIGURABLE, from both surfaces. The assertion
    # above compares the default constant with itself, so a tool that ignored
    # `statement_timeout_ms` entirely (and `main()`'s `--statement-timeout` with
    # it) stayed green — measured on a /tmp copy (#15196 review cycle 2).
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES,
                statement_timeout_ms=1234)
    #: The value is asserted by the pin above (`_assert_every_record_read_is_bounded`
    #: with 1234): the bound that COVERS each read must be the requested one.
    #: ⛔ A run on the FLAG PATH is a run: measured at #15279 review cycle 2, a
    #: session-level (pool-leaking) bound, and a bound installed while autocommit,
    #: both shipped green on this path alone while this check covered only the
    #: first measurement.
    _assert_every_record_read_is_bounded(armed["conns"], 1234)
    rc = _run(armed, scoped_rows=1, graph_resident=1,
              argv_extra=("--statement-timeout", "777"))
    assert rc == rtc.EXIT_OK
    #: (…and the CLI value is asserted the same way, with 777.)
    _assert_every_record_read_is_bounded(armed["conns"], 777)


def test_a_census_that_flips_the_mode_for_the_counts_is_refused(armed, monkeypatch):
    """The #15196 review cycle 3 shape: bound installed NON-autocommit, then flipped.

    `measure()` installs `set_config('statement_timeout', %s, true)` on the
    still-default handle; this mutant then runs the census with
    `conn.autocommit = True` (no open transaction for the setting to live in, so
    it bounds nothing) and restores the mode before returning.

    The exit-state assertion cannot see that: `autocommit is False` again by the
    time `measure()` returns. So the pin has to be the modelled coverage of each
    READ — which is why the model consults `autocommit` when it samples, not only
    `_apply_bound` when the bound statement runs.

    ⛔ Non-vacuity, measured while writing this test: with `bounded_seen`
    computed as `local_bound or session_bound` (the pre-fix model) the flip is
    invisible — `local_bound` is still True, every census read reports itself
    covered, and this test's `pytest.raises` fails because NOTHING reddens.
    """
    from tortoise import record_writer

    class _FlipAfterBound(_Cursor):
        """The mutant: flip the mode as soon as the bound is installed."""

        def execute(self, sql: str, params=None):
            super().execute(sql, params)
            if _bound_kind(sql, params) == "local":
                self._conn.autocommit = True

    class _MutantConn(_Conn):
        def cursor(self):
            return _FlipAfterBound(self)

        def rollback(self) -> None:
            #: …and restored before returning, exactly as the mutant does, so the
            #: exit-state assertion stays green and the per-read model is the
            #: ONLY thing that can refuse this run.
            self.autocommit = False
            super().rollback()

    def _connect(dsn, *, connect_timeout=None):
        conn = _MutantConn()
        armed["conn"] = conn
        armed["conns"].append(conn)
        return conn

    monkeypatch.setattr(record_writer, "_default_connect", _connect)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    assert armed["conn"].autocommit is False, (
        "the mutant must leave a clean EXIT state, or this test would be proving "
        "the exit-state assertion instead of the per-read model")
    with pytest.raises(AssertionError, match="ran UNBOUNDED"):
        _assert_every_record_read_is_bounded(armed["conns"], 777)


def _mutant_connect(armed, monkeypatch, conn_cls):
    """Point the census at `conn_cls` and record it like the real fixture does."""
    from tortoise import record_writer

    def _connect(dsn, *, connect_timeout=None):
        conn = conn_cls()
        armed["conn"] = conn
        armed["conns"].append(conn)
        return conn

    monkeypatch.setattr(record_writer, "_default_connect", _connect)


def test_a_census_that_resets_the_bound_is_refused(armed, monkeypatch):
    """`RESET statement_timeout` RESTORES the role default (0) — the model follows it.

    The install is tracked, so a model that only tracked INSTALLS would keep
    reporting every later read as covered while each one runs unbounded
    (#15279 review cycle 4).
    """

    class _ResetAfterBound(_Cursor):
        def execute(self, sql: str, params=None):
            super().execute(sql, params)
            if _bound_kind(sql, params) == "local":
                super().execute("RESET statement_timeout")

    class _MutantConn(_Conn):
        def cursor(self):
            return _ResetAfterBound(self)

    _mutant_connect(armed, monkeypatch, _MutantConn)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    with pytest.raises(AssertionError, match="ran UNBOUNDED"):
        _assert_every_record_read_is_bounded(armed["conns"], rtc.DEFAULT_STATEMENT_TIMEOUT_MS)


@pytest.mark.parametrize("neutraliser", [
    "SET LOCAL statement_timeout = 0",
    #: A unit suffix does not make zero not-zero, and a LEADING zero is still
    #: zero — each of these shipped 24 unbounded counts green while the parse
    #: reported "unreadable, leave the model alone" (#15279 review cycle 7).
    "SET LOCAL statement_timeout = '0s'",
    "SET LOCAL statement_timeout = '0ms'",
    "SET LOCAL statement_timeout = '000'",
    "SET LOCAL statement_timeout = '0d'",
    "SET LOCAL statement_timeout TO DEFAULT",
    "DISCARD ALL",
    "RESET ALL",
])
def test_a_census_that_neutralises_the_bound_is_refused(armed, monkeypatch, neutraliser):
    """The bound is removed by its VALUE (or by DISCARD), without the word RESET.

    `0` disables the timeout, `DEFAULT` restores the role default (0 on the app
    role), `DISCARD ALL` drops the session state — each leaves all 24 counts
    unbounded while an install-only model still calls them covered
    (#15279 review cycle 5).
    """

    class _Neutralised(_Cursor):
        def execute(self, sql: str, params=None):
            super().execute(sql, params)
            if _bound_effect(sql, params)[0] == "local":
                super().execute(neutraliser)

    class _MutantConn(_Conn):
        def cursor(self):
            return _Neutralised(self)

    _mutant_connect(armed, monkeypatch, _MutantConn)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    with pytest.raises(AssertionError, match="ran UNBOUNDED"):
        _assert_every_record_read_is_bounded(armed["conns"], rtc.DEFAULT_STATEMENT_TIMEOUT_MS)


@pytest.mark.parametrize("longer", ["86400000", "1d"])
def test_a_second_install_of_a_longer_bound_is_refused(armed, monkeypatch, longer):
    """The bound that COVERS the reads must be the one the run reports.

    A membership claim ("the default appears among the handle's statements") was
    satisfied by the first install while a second install of 86400000 ms covered
    all 24 counts — 44 passed with `--json` reporting 30000, and `origin/main`'s
    pin caught that mutant (#15279 review cycle 6).
    """

    class _SecondInstall(_Cursor):
        def execute(self, sql: str, params=None):
            super().execute(sql, params)
            if _bound_effect(sql, params)[0] == "local":
                super().execute(
                    "SELECT set_config('statement_timeout', %s, true)", (longer,))

    class _MutantConn(_Conn):
        def cursor(self):
            return _SecondInstall(self)

    _mutant_connect(armed, monkeypatch, _MutantConn)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    with pytest.raises(AssertionError, match="covered by a DIFFERENT scan bound"):
        _assert_every_record_read_is_bounded(
            armed["conns"], rtc.DEFAULT_STATEMENT_TIMEOUT_MS)


@pytest.mark.parametrize("neutraliser", [
    "SELECT 1; RESET ALL",      # a removal that is NOT the first token
    "ROLLBACK",                 # a transaction end spelled as SQL, not conn.rollback()
])
def test_a_neutraliser_that_is_not_the_first_token_is_refused(armed, monkeypatch, neutraliser):
    """A statement string may carry several commands, and a transaction end may be
    spelled in SQL. Reading only the statement's HEAD missed both (#15279 review
    cycle 8)."""

    class _TailNeutralised(_Cursor):
        def execute(self, sql: str, params=None):
            super().execute(sql, params)
            if _bound_effect(sql, params)[0] == "local":
                super().execute(neutraliser)

    class _MutantConn(_Conn):
        def cursor(self):
            return _TailNeutralised(self)

    _mutant_connect(armed, monkeypatch, _MutantConn)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    with pytest.raises(AssertionError, match="ran UNBOUNDED"):
        _assert_every_record_read_is_bounded(
            armed["conns"], rtc.DEFAULT_STATEMENT_TIMEOUT_MS)


def test_an_unreadable_bound_value_is_refused(armed, monkeypatch):
    """A value this pin cannot read is not proof of anything — refuse, don't bless."""

    class _Unreadable(_Cursor):
        def execute(self, sql: str, params=None):
            super().execute(sql, params)
            if _bound_effect(sql, params)[0] == "local":
                super().execute("SET LOCAL statement_timeout = 'ages'")

    class _MutantConn(_Conn):
        def cursor(self):
            return _Unreadable(self)

    _mutant_connect(armed, monkeypatch, _MutantConn)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    with pytest.raises(AssertionError, match="value this pin cannot read"):
        _assert_every_record_read_is_bounded(
            armed["conns"], rtc.DEFAULT_STATEMENT_TIMEOUT_MS)


def test_the_read_matcher_covers_the_bare_and_TABLE_forms():
    """Both tolerance branches, directly: each is one line a tidy-up could drop.

    Measured at #15279 review 9: deleting either leaves the suite green, and each is
    load-bearing (the `TABLE` one against an invisible read, the bare-name one
    against a census that reports `named []`).
    """
    assert _reads_record_table("SELECT count(*) FROM point")
    assert _reads_record_table("SELECT count(*) FROM point -- table x")
    assert _reads_record_table("TABLE point")
    assert _reads_record_table("SELECT count(*) FROM public.point")
    assert not _reads_record_table("SELECT 1")
    assert _tables_named(["SELECT count(*) FROM point"]) == ["point"]
    assert sorted(_tables_named([f"SELECT count(*) FROM {t}" for t in TABLES])) \
        == sorted(TABLES)


def test_a_TABLE_shorthand_read_before_the_bound_is_refused(armed, monkeypatch):
    """`TABLE point` reads a table with no `FROM` at all — it must be graded."""

    class _TableShortcut(_Conn):
        def __init__(self) -> None:
            super().__init__()
            self._seeded = False

        def cursor(self):
            if not self._seeded:
                self._seeded = True
                _Cursor(self).execute("TABLE point")
            return _Cursor(self)

    _mutant_connect(armed, monkeypatch, _TableShortcut)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    with pytest.raises(AssertionError, match="ran UNBOUNDED"):
        _assert_every_record_read_is_bounded(
            armed["conns"], rtc.DEFAULT_STATEMENT_TIMEOUT_MS)


def test_a_session_bound_that_is_RESET_before_returning_is_refused(armed, monkeypatch):
    """The EXIT state can be clean while the reads leaked: pin locality AT THE READ.

    A tool that installs a session-level bound over the census and RESETs it on the
    way out leaves `autocommit is False`, no session bound at exit, and a leaked
    setting on the way through — which is why the guard's message says a
    normal-path reset still leaks on every exceptional one (#15279 review 9). Only
    `assert h.local_seen[i]` catches that shape: measured, deleting it left all 54
    tests green.
    """

    class _SessionThenReset(_Cursor):
        def execute(self, sql: str, params=None):
            super().execute(sql, params)
            if _bound_effect(sql, params)[0] == "local":
                super().execute(
                    "SELECT set_config('statement_timeout', %s, false)", ("30000",))

    class _ResetAtEnd(_Conn):
        def cursor(self):
            return _SessionThenReset(self)

        def rollback(self) -> None:
            _Cursor(self).execute("RESET statement_timeout")   # clean EXIT state
            super().rollback()

    _mutant_connect(armed, monkeypatch, _ResetAtEnd)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    with pytest.raises(AssertionError, match="SESSION-level statement timeout"):
        _assert_every_record_read_is_bounded(
            armed["conns"], rtc.DEFAULT_STATEMENT_TIMEOUT_MS)


def test_a_handle_left_with_a_session_level_bound_is_refused(armed, monkeypatch):
    """A session-level bound's harm is the LEAK, so no read has to follow it.

    A pin that grades only READS cannot see this one: the leak is installed after
    the last count (#15279 review cycle 4).
    """

    class _LeakyConn(_Conn):
        def rollback(self) -> None:
            self.cursor().execute(
                "SELECT set_config('statement_timeout', %s, false)", ("30000",))
            super().rollback()

    _mutant_connect(armed, monkeypatch, _LeakyConn)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    with pytest.raises(AssertionError, match="left with a SESSION-level"):
        _assert_every_record_read_is_bounded(armed["conns"], rtc.DEFAULT_STATEMENT_TIMEOUT_MS)


def test_a_record_read_under_another_SET_LOCAL_is_refused(armed, monkeypatch):
    """`SET LOCAL` of ANY OTHER setting is not the scan bound — both directions.

    Without the name check, `SET LOCAL search_path TO public` counted as the bound
    and an unbounded read of `point` before the real bound shipped green;
    `SET search_path TO public` counted as a leak and refused a correct tool
    (#15279 review cycle 4).
    """

    class _StrayReadConn(_Conn):
        """A read of `point` under `SET LOCAL search_path`, BEFORE any bound."""

        def __init__(self) -> None:
            super().__init__()
            self._seeded = False

        def cursor(self):
            if not self._seeded:
                self._seeded = True
                seed = _Cursor(self)
                seed.execute("SET LOCAL search_path TO public")
                seed.execute("SELECT count(*) FROM point")
            return _Cursor(self)

    _mutant_connect(armed, monkeypatch, _StrayReadConn)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    with pytest.raises(AssertionError, match="ran UNBOUNDED"):
        _assert_every_record_read_is_bounded(armed["conns"], rtc.DEFAULT_STATEMENT_TIMEOUT_MS)

    #: …and the OTHER direction: a `SET LOCAL` of another setting must not CLEAR a
    #: bound that is already installed. ⚠️ This half pins the BEHAVIOUR, not the
    #: name check: with the value arm in place, `SET LOCAL search_path TO public`
    #: fails the `statement_timeout = <v>` parse and returns "no change" whether or
    #: not the early-out exists (re-measured at #15279 review 9: still green
    #: without it), so the
    #: early-out is legibility, and the comment there says so (#15279 review
    #: cycle 7 corrected this one's earlier claim).
    class _SearchPathAfterBound(_Cursor):
        def execute(self, sql: str, params=None):
            super().execute(sql, params)
            if _bound_effect(sql, params)[0] == "local":
                super().execute("SET LOCAL search_path TO public")

    class _Both(_Conn):
        def cursor(self):
            return _SearchPathAfterBound(self)

    armed["conns"].clear()
    _mutant_connect(armed, monkeypatch, _Both)
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    _assert_every_record_read_is_bounded(armed["conns"], rtc.DEFAULT_STATEMENT_TIMEOUT_MS)


def test_the_bound_classifier_reads_the_setting_and_the_locality_argument():
    """The classifier's contract, including the two ways it used to be wrong.

    `#15279` review cycle 4: the `SET`/`RESET` arm did not check WHICH setting it
    named (a `SET LOCAL search_path` was graded as the bound, a `SET search_path`
    as a leak), and locality was decided by counting binds instead of reading the
    third argument.
    """
    local_two_binds = ("SELECT set_config('statement_timeout', %s, %s)",
                       ("30000", True))
    session_two_binds = ("SELECT set_config('statement_timeout', %s, %s)",
                         ("30000", False))
    assert _bound_kind(*local_two_binds) == "local"
    assert _bound_kind(*session_two_binds) == "session"
    assert _bound_kind("SELECT set_config('statement_timeout', %s, true)",
                       ("30000",)) == "local"
    assert _bound_kind("SELECT set_config(%s, %s, true)",
                       ("statement_timeout", "30000")) == "local"
    assert _bound_kind("SET LOCAL statement_timeout = 30000", None) == "local"
    assert _bound_kind("SET statement_timeout = 30000", None) == "session"
    assert _bound_kind("RESET statement_timeout", None) == "clear"
    # …and a statement about ANY OTHER setting is not the scan bound:
    #: The value decides a removal in ONE place: if this case is dropped from the
    #: classifier, the `_apply_bound` arm must still carry it — and vice versa.
    #: Either copy alone was removable with the suite green (#15279 review cycle 6).
    assert _bound_kind("SELECT set_config('statement_timeout', '0', true)", None) == "clear"
    #: …and an ARGUMENT the heuristic could not read is not a removal: a literal
    #: value, a bind inside `SET … = %s`, and text AFTER the call were each graded
    #: "removed" and reddened a correct tool with a false cause (#15279 review
    #: cycle 6).
    assert _bound_kind("SELECT set_config('statement_timeout', '30000', true)", None) == "local"
    assert _bound_kind("SET LOCAL statement_timeout = %s", ("30000",)) == "local"
    assert _bound_kind("SELECT set_config('statement_timeout', %s, true), 1",
                       ("30000",)) == "local"
    #: An UNREADABLE value is not a removal and not a pass: the pin refuses rather
    #: than blessing a read it cannot prove bounded.
    assert _bound_kind("SET LOCAL statement_timeout = 'soon'", None) == "unknown"
    #: …and every unit Postgres documents parses, `d` included (`'1d'` shipped a
    #: 24-hour bound green while it read as unreadable — #15279 review cycle 8):
    assert _bound_effect("SET LOCAL statement_timeout = '1d'", None) == ("local", 86_400_000)
    assert _bound_kind("SET LOCAL statement_timeout = '0d'", None) == "clear"
    #: A removal that is not the FIRST token, and a SQL-level transaction end:
    assert _bound_kind("SELECT 1; RESET ALL", None) == "clear"
    assert _bound_kind("ROLLBACK", None) == "end"
    assert _bound_kind("SET LOCAL search_path TO public", None) is None
    assert _bound_kind("SET search_path TO public", None) is None
    assert _bound_kind("RESET search_path", None) is None
    assert _bound_kind("SELECT current_setting('statement_timeout')", None) is None
    #: …and the removals that need no `RESET`: the VALUE decides (`0` disables the
    #: timeout, `DEFAULT` restores the role default), and `DISCARD`/`RESET ALL`
    #: drop it outright (#15279 review cycle 5).
    assert _bound_kind("SET LOCAL statement_timeout = 0", None) == "clear"
    assert _bound_kind("SET LOCAL statement_timeout = '0s'", None) == "clear"
    assert _bound_kind("SET LOCAL statement_timeout = '000'", None) == "clear"
    assert _bound_kind("SELECT set_config('statement_timeout', '0ms', true)", None) == "clear"
    #: …and trailing text does not make a real bound unreadable:
    assert _bound_effect("SET LOCAL statement_timeout = %s  -- scan bound",
                         ("30000",)) == ("local", 30000)
    assert _bound_effect("SET LOCAL statement_timeout = 30000 /* bound */",
                         None) == ("local", 30000)
    assert _bound_kind("SET LOCAL statement_timeout TO DEFAULT", None) == "clear"
    assert _bound_kind("DISCARD ALL", None) == "clear"
    assert _bound_kind("RESET ALL", None) == "clear"
    #: The value is parsed to ms, so a unit-suffixed literal is the same bound and
    #: `300000` is not confused with `30000`:
    assert _bound_effect("SET LOCAL statement_timeout = '30s'", None)[1] == 30000
    assert _bound_effect("SELECT set_config('statement_timeout', %s, true)",
                         ("300000",))[1] == 300000


def test_scope_connection_is_the_only_scoper():
    """Source-level: the predicate must not be re-implemented in the tool.

    The tool may SPELL `WHERE org_id = %s AND graph_id = %s` (it is a filter on
    the plan), but it must not set the GUC itself — that is
    `record_projection.scope_connection`'s job, and a second `set_config` is a
    second definition of the boundary.
    """
    import ast

    source = (REPO_ROOT / "tools" / "record_tenant_count.py").read_text(
        encoding="utf-8")
    assert "scope_connection" in source
    # The assertion is about EXECUTABLE code, so docstrings are excluded — and
    # they are excluded for real: `ast.walk` collects every `Constant` str
    # INCLUDING docstrings, so the old comment claimed an exemption the code did
    # not implement and a future docstring naming `set_config` would have failed
    # a test about executable code (#15176 review P3). Comments are invisible to
    # the AST and need no handling.
    tree = ast.parse(source)
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
            continue
        body = node.body or []
        if (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            docstrings.add(id(body[0].value))
    literals: list[str] = []
    calls: list[str] = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docstrings):
            literals.append(node.value)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            calls.append(node.func.attr)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.append(node.func.id)
    # The assertion is about the TENANT GUC, not about `set_config` in general:
    # this tool legitimately bounds its own statements with
    # `set_config('statement_timeout', …)` (the scan bound), and a blanket ban
    # would fail on that while proving nothing about the tenancy boundary. What
    # must never appear is a SECOND definition of `app.current_org_id`.
    tenant_setters = [s for s in literals
                      if "set_config" in s and "current_org_id" in s]
    assert not tenant_setters, (
        "the tenant GUC is installed by record_projection.scope_connection(); a "
        f"literal set_config('app.current_org_id', …) here would be a second "
        f"definition of the boundary: {tenant_setters!r}")
    assert "set_config" not in calls, calls
    assert "scope_connection" in calls, (
        "the scoped count must go through the one declaration")


def test_json_is_the_same_verdict_the_text_prints(armed, capsys):
    """A scheduled runner reads `--json`; the human reads the text. One answer.

    Both surfaces are asserted, not only `--json`: the text path goes through
    `_render()`, which had no assertion at all, so a divergence there would have
    shipped unmeasured (#15176 review P3).
    """
    armed["scoped_rows"] = 2
    assert rtc.main(["--org-id", ORG, "--graph-id", GRAPH, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == rtc.VERDICT_PRESENT
    assert payload["org_id"] == ORG and payload["graph_id"] == GRAPH
    assert payload["rows_scoped"] == 2 * len(payload["tables"])
    assert set(payload["tables"]) == set(payload["tables_raw"]), (
        "every table must report BOTH counts, or the artifact is half-measured")
    assert "rows_data_scoped" in payload and "data_tables" in payload, (
        "the decisive reading must be on the machine surface, or a runner is "
        "grading the census it does not mean")
    # The default census must be the WHOLE declaration, not a subset that still
    # satisfies every self-referential count assertion above: dropping
    # `journal_event`, `session_narrative` or `graph_event` from `_tables()`
    # would otherwise leave this suite green while the documented twelve-table
    # census stopped being what the tool counts (#15176 review P3).
    from tortoise.record_projection import THE_RECORD_TABLES

    assert set(payload["tables"]) == set(THE_RECORD_TABLES), (
        "the default census must count every declared record table")

    assert rtc.main(["--org-id", ORG, "--graph-id", GRAPH]) == 0
    text = capsys.readouterr().out
    assert rtc.VERDICT_PRESENT in text, text
    assert (f"data rows, all data tables: {payload['rows_data_scoped']}"
            in text), (
        "the human surface must print the same decisive reading as --json", text)
    # …and the NODE-denominated reading beside it: `data rows` sums ≈2 rows per
    # node, so a reader who sees the sum next to `graph resident` without this
    # figure can read a complete record as oversupplied. Dropping the field left
    # the suite green (#15196 review cycle 2).
    assert f"identity rows: {payload['rows_nodes_scoped']}" in text, (
        "the always-on line must carry the reading comparable to "
        "`graph resident`, and it must name it in the RECORD's unit: the same "
        "figure is called `identity rows` in the warning below it, so calling it "
        "`node rows` here is one quantity under two units beside the operand a "
        "reader is about to supply (#15208 review round 8, P1)", text)


def test_a_bypassing_role_refuses_rather_than_answering(armed, capsys):
    """The tool's own premise: a bypassing DSN would make `scoped == raw`.

    `_apply_tenant_scope` refuses superuser / BYPASSRLS / member / table-owner,
    and no test drove that refusal — the fakes all answered `(ORG, False)`. The
    behaviour it defends is the tool's whole measurement: a count taken on a
    connection that crosses tenants is not a population, so it must exit 1 and
    print NO verdict rather than a number that looks like one.
    """
    rc = _run(armed, scoped_rows=5, bypassing=True)
    assert rc == rtc.EXIT_ERROR
    captured = capsys.readouterr()
    assert captured.out.strip() == "", "a refused scope must print no verdict"
    assert "BYPASSES RLS" in captured.err, captured.err


def test_a_connection_whose_posture_is_unreadable_also_refuses(armed, capsys):
    """`bypassing is None` is unverifiable, and unverifiable is not verified."""
    rc = _run(armed, scoped_rows=5, bypassing=None)
    assert rc == rtc.EXIT_ERROR
    assert capsys.readouterr().out.strip() == ""


def test_the_connection_is_always_released(armed):
    """A diagnostic that leaks a pooled handle damages the thing it measures."""
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    assert armed["conn"].closed == 1
    assert armed["conn"].rolled_back == 1


def test_render_takes_the_residency_as_a_parameter(armed):
    """The library path must not need `main()` to have stamped the dict.

    `_render` read `result["graph_resident"]`, a key only `main()` sets, so
    `_render(measure(...) | verdict_for(...))` printed a GAP verdict with NO
    `graph resident` figure on its count line — the reader who supplied a
    residency could not see what the record was being compared against. The one
    discriminating assertion is the figure itself; the old code printed the
    verdict word correctly, so asserting only that would have passed.
    (`EMPTY-SCOPE-UNJUDGED` additionally emitted a trailing clause claiming no
    residency was given; that clause cannot appear under a GAP verdict, so it is
    not asserted here — #15196 review P3.)
    """
    armed["scoped_by_table"] = {"record_cursor": 1}
    result = rtc.measure(org_id=ORG, graph_id=GRAPH)
    result["verdict"] = rtc.verdict_for(result, 120)
    text = rtc._render(result, 120)
    assert text.startswith(rtc.VERDICT_GAP), text
    assert "graph resident: 120" in text, (
        "the residency supplied to _render must reach the count line", text)

    # …and the un-judged path must carry it too, where the trailing clause could
    # otherwise deny the residency the reader just passed in.
    result["verdict"] = None  # `verdict_for` returns an already-decided verdict
    result["verdict"] = rtc.verdict_for(result, 0)
    text = rtc._render(result, 0)
    assert text.startswith(rtc.VERDICT_EMPTY_UNJUDGED), text
    assert "graph resident: 0" in text, text
    assert "no --graph-resident given" not in text, (
        "resident 0 IS a residency; the clause must not claim none was given",
        text)


def test_the_row_sum_label_matches_what_this_run_counted(armed, capsys):
    """`all data tables` may only be printed when the run counted all of them.

    `measure(tables=…)` is public and a subset may omit data tables, so the label
    has to come from `result["data_tables"]` — the tables this run ACTUALLY
    counted — or the count line makes a completeness claim its own dict
    contradicts (#15196 review cycle 2).
    """
    result = rtc.measure(org_id=ORG, graph_id=GRAPH, tables=("point",))
    result["verdict"] = rtc.verdict_for(result, None)
    text = rtc._render(result)
    assert "data rows, data tables counted: 0" in text, text
    assert "all data tables" not in text, (
        "a one-table census may not claim it counted every data table", text)
    # ⛔ An UNCOUNTED table must be reported as absent, never as a zero: printing
    # the figure here as `0` would be the "not-measured filed as a zero" collapse
    # this tool exists to prevent. ⚠️ The spelling is the renderer's LIVE one —
    # `identity rows:` on `_render`'s `counts` line. An earlier cut of this
    # assertion pinned `node rows`, a label the tool no longer emits at all, so it
    # passed over ANY implementation, one that printed the zero included (measured
    # on this rebase: that string occurs nowhere in `tools/record_tenant_count.py`).
    assert "identity rows:" not in text, (
        "`node_identity` was not in the census; the figure must be omitted, "
        "not printed as 0", text)

    # …and the full census still says so — and DOES print the figure, which is what
    # keeps the assertion above from passing over a renderer that never emits the
    # label at all (the vacuity it was just repaired from).
    rc = _run(armed, scoped_by_table={"node_identity": 1, "point": 1},
              graph_resident=1)
    assert rc == rtc.EXIT_OK
    text = capsys.readouterr().out
    assert "data rows, all data tables: 2" in text, text
    assert "identity rows: 1" in text, (
        "the counted census must PRINT the identity-row figure — otherwise the "
        "omission asserted above is vacuous", text)


def test_a_tool_only_diff_selects_this_pin():
    """A diff to `tools/record_tenant_count.py` must select the file that pins it.

    `tools/` is a flat `NON_PYTHON_PREFIXES` entry, so `_keep_changed` DROPS a
    tool-only path and `select()` takes the docs-only early return. MEASURED
    before the `CORE_ALSO` entry this test pins:
    `--changed-files tools/record_tenant_count.py` -> `surfaces: []`, and this
    file ABSENT from `test_files` — so the tool's scoped/raw pair,
    `EMPTY-SCOPE-UNJUDGED` and the `RECORD-GAP` exit 3 could all be weakened on
    a tool-only diff with every falsifier asleep (the #1349/#3332/#3616
    silent-drop class). This is the fail-OPEN direction for THIS tool: deciding
    whether a deployment's record is empty is its whole job, so the diff most
    worth guarding is an edit to the deciding code.
    """
    from tools import ci_selection

    selection = ci_selection.select(
        ["tools/record_tenant_count.py"], "pull_request", ci_selection.load_manifest()
    )
    assert "core" in (selection.get("surfaces") or []), selection.get("surfaces")
    files = selection.get("test_files")
    if files == "ALL":
        return
    assert "test_15170_record_tenant_count.py" in files, (
        "a diff to tools/record_tenant_count.py no longer selects its own pin — "
        "the `CORE_ALSO` entry was dropped or the prefix behaviour changed"
    )


def test_every_exit_code_is_pinned_as_the_digit_a_shell_consumer_acts_on():
    """⛔ The DIGITS, not the module's own names.

    The exit-code assertions elsewhere in this file compare the return value
    against a constant that lives in the module UNDER TEST, so a collapse was
    invisible: measured on `origin/main` (27 tests), `EXIT_GAP = EXIT_OK` and
    `EXIT_NOT_ARMED = EXIT_OK` left every one of them green (`27 passed`), while
    only `EXIT_UNJUDGED` was genuinely pinned, by `assert rc != rtc.EXIT_OK`.
    The `EXIT_OK` assertions do not help either — a collapse makes those
    trivially true.

    That matters most for `RECORD-GAP`: it is the verdict a shell consumer of the
    documented `if …; then evict; fi` shape acts on, so collapsing it onto 0 arms
    an irreversible eviction (#13989) on the one state the tool exists to name.
    A documented exit status is a PUBLIC CONTRACT — this test is the contract's
    copy that a refactor inside the module cannot rewrite.
    """
    assert rtc.EXIT_OK == 0
    assert rtc.EXIT_ERROR == 1, "an unreadable record must not look like a gap"
    assert rtc.EXIT_USAGE == 2, (
        "a refused invocation must not look like a measured state")
    assert rtc.EXIT_GAP == 3, (
        "RECORD-GAP is the eviction-gate verdict; collapsing it onto 0 arms "
        "deletion on a state nobody measured")
    assert rtc.EXIT_NOT_ARMED == 4, (
        "NOT-ARMED is 'the record cannot answer', never 'the record is empty'")
    assert rtc.EXIT_UNJUDGED == 5, (
        "an unmeasured state may never share 0 with RECORD-PRESENT")
    # …and every one of them is distinct, which is the property the digits above
    # are a spelling of: two states that share a code are one state to a runner.
    codes = (rtc.EXIT_OK, rtc.EXIT_ERROR, rtc.EXIT_USAGE, rtc.EXIT_GAP,
             rtc.EXIT_NOT_ARMED, rtc.EXIT_UNJUDGED)
    assert len(set(codes)) == len(codes), f"exit codes collide: {codes}"


def test_the_floor_comparison_states_the_six_label_axis_it_is_on():
    """`node_identity` is one row per (label, key) FILED, over SIX labels — never "per node".

    `node_identity.node_label` is CHECK-restricted to
    `('Point','Event','Subject','Object','Source','Session')`
    (`supabase/migrations/20261012000001_record_event_stream.sql:55`), and a
    graph also holds labels with NO identity row — the record's own code names
    the gap (`record_projection.py:5578-5581`: ":Tag has no `tag` table, so the
    record holds no `(Tag, key)` identity"; `:5755` repeats it).

    So the floor warning's operand has to be on the record's own axis over those
    SIX labels. With a `:Point`-only operand `node_identity`'s total can never
    fall below it over a COMPLETE record, so the warning is inert there; with an
    all-labels operand (what `--graph-resident`'s help used to say) it fires on a
    complete record. Both were measured against `_render` by the post-merge
    review, and an eviction gate reads this line.

    Pinned in both directions: the labels ARE the record's declaration, and the
    text SAYS so.
    """
    from tortoise.record_projection import NODE_TABLES

    labels = rtc.identity_labels()
    assert set(labels) == {label for label, _key in NODE_TABLES.values()}, (
        "the identity labels must be the record's own declaration "
        f"(NODE_TABLES), not a hand-kept list: {labels}")
    assert len(labels) == 6, (
        "six labels is the CHECK constraint's set; a seventh here (or one "
        f"dropped) silently changes which nodes the floor warning can see: {labels}")

    # …and the operator-facing surfaces name the axis, so the warning cannot be
    # fired against the wrong operand without the reader being told.
    help_text = rtc._build_parser().format_help()
    # ⚠️ `format_help()` WRAPS, so a multi-word phrase can straddle a newline and
    # a substring assertion on the raw text is a false-block machine (measured:
    # `not guarantee label` failed here while the help does say it, broken across
    # `label`\n`order`). Every phrase check below runs on the unwrapped form.
    flat_help = " ".join(help_text.split())

    def _after(text, needle, span=130):
        """The text FOLLOWING *needle*, lowercased — the claim's own window.

        Assertions on this file's prose are keyed on the window around a TOKEN
        (a label name, `node_key`), never on a spelled sentence: a pin on an
        exact phrase false-blocks a later HONEST re-cut of correct prose, which
        is a worse failure than the rot it was meant to stop (#15208 review
        round 3, P3 — this file's pins were strictest on the wording carrying
        least meaning). A token is stable because it is the thing the reader
        acts on.
        """
        i = text.lower().index(needle.lower())
        return text[i:i + span].lower()

    # ⛔ POLARITY, not mere presence, and EVERY occurrence — round 3 measured
    # that token-presence passes a sentence asserting the negation, and round 4
    # measured two further ways past the first attempt at this: a denial placed
    # AFTER the word `Source` ("…projected as a `Source` LABEL only and gets NO
    # identity row"), and a falsified SECOND `:Document` mention while the first
    # stayed true (`.index()` reads one occurrence). So this walks every
    # occurrence and refuses the DENIAL PHRASES themselves. A phrase list, not a
    # bare negation token: true prose legitimately negates OTHER things nearby
    # ("Do not derive it from `labels(n)[0]`: the engine does not guarantee
    # label order"), and a token scan reds on those (measured).
    _DENIALS = (
        "no identity", "no row", "gets no", "files no", "contributes none",
        "not counted", "does not count", "does not get", "is not counted",
        "never counted",
        # ⚠️ A phrase list is a TRIPWIRE, not a proof: each round finds another
        # way to deny this in English. These are the ones a reviewer named, plus
        # the common synonyms — the point is that any of them reds, so a re-word
        # that denies the claim is caught even when it avoids the first spelling.
        "exempt", "skips", "omit", "exclude", "ignore", "absent",
        "contributes nothing", "no such", "asks nothing", "nothing of it",
        "never filed", "not filed", "nothing is filed",
    )
    def _claim_window(text, start, cap=600):
        """The CLAIM's own sentence, starting at index *start*: to the next `. `.

        A fixed CHARACTER window is a defeatable pin — round 5 measured that a
        denial padded 180 chars downstream falls outside a 190-char window. A
        claim is a SENTENCE, so the window is the sentence: any denial of the
        same claim lands inside it however far it is padded, while a denial in a
        LATER sentence is correctly out of scope (it is not this claim). `cap`
        only bounds the pathological case of a huge sentence.

        ⛔ It takes an INDEX, not a needle: passing a slice of the token as a
        needle re-finds the FIRST occurrence, so every mention was graded
        against the first one's sentence and a falsified SECOND mention passed
        (measured).
        """
        rest = text[start:start + cap]
        # Two sentences — a denial one sentence later is the same claim asserted
        # false, not a different claim (measured: "…projected as a `Source` row.
        # It gets no identity row at all" passed a one-sentence window). Stop
        # early at a DIFFERENT backticked label (`:Tag`), because a contrast
        # sentence about another label is genuinely another claim.
        idx = 0
        for _ in range(2):
            j = rest.find(". ", idx)
            if j < 0:
                break
            idx = j + 2
        win = rest[:idx] if idx else rest
        # Stop early at a DIFFERENT backticked label ONLY when it starts a new
        # clause (`. ` / `; ` before it): a contrast sentence about another label
        # is genuinely another claim, but a contrast INSIDE this sentence is not —
        # round 6 measured that an unconditional cut deleted a same-sentence
        # denial (`…counts it — unlike `:Tag`, it gets no identity row — while…`).
        k = win.find("`:", 2)
        while k > 0:
            prefix = win[max(0, k - 3):k]
            if prefix.endswith(". ") or prefix.endswith("; "):
                win = win[:k]
                break
            k = win.find("`:", k + 1)
        return win.lower()

    def _asserts_row_rule(text, what):
        """"one row per (label, key) FILED" — asserted with its POLARITY.

        Token presence is not a claim: round 7 measured that
        ``holds ONE row per (label, key) the PROJECTION filed`` → ``… filed (in
        practice one row per node),`` and the warning's ``not one row per graph
        node`` → ``-- i.e. one row per graph node`` BOTH left 30 passed, with
        `(label, key)` still sitting in the text. So every "one row per node"
        form must be NEGATED (within three words before it, no clause break),
        and the affirmative form must name `(label, key)`.
        """
        assert "(label, key)" in text, (
            f"{what} must state the (label, key) FILED row rule", text)
        low = text.lower()
        negated = re.compile(r"\b(?:not|never)\s+(?:\w+\s+){0,3}$")
        # A REGEX over the family, not three literals: round 8 measured that
        # inserting the noun this file uses everywhere else ("one IDENTITY row
        # per node") passed the literal list on both surfaces.
        # Separators are `[\s-]`, not a literal space: round 9 measured that
        # "holds one-row-per-node (label, key) the PROJECTION filed" — the
        # affirmative falsehood this arm exists for — passed GREEN, because the
        # compact form has no spaces to match.
        for match in re.finditer(
                r"one[\s-](?:[\w'-]+[\s-])?row[\s-]per[\s-](?:graph'?s?[\s-])?node",
                low):
            phrase, i = match.group(0), match.start()
            # The negation may be separated by up to three words
            # ("not in practice one row per node") but not by a clause break, so
            # a denial in an EARLIER clause cannot bless this one.
            prefix = low[max(0, i - 32):i]
            assert negated.search(prefix), (
                f"{what} states {phrase!r} AFFIRMATIVELY — that is the rule the "
                f"record contradicts (a node never filed has zero rows, a node "
                f"filed under two labels has two): {low[max(0, i-60):i+60]!r}")

    def _asserts_projected_as_source(text, what):
        """EVERY `:Document` mention says it is counted under `Source`.

        The claim is directional — the record files this node, so a reader must
        NOT exclude it — and presence cannot tell the two apart (`Source` is in
        the six-label list either way). Each mention's SENTENCE must name
        `Source` and must not carry a denial of filing/counting, in either order
        relative to `Source`: round 4 measured that checking only the text BEFORE
        `Source` passes a denial placed after it.
        """
        low = text.lower()
        positions = []
        start = 0
        while True:
            i = low.find(":document", start)
            if i < 0:
                break
            positions.append(i)
            start = i + 1
        assert positions, f"{what} must mention `:Document` at all"
        for pos in positions:
            window = _claim_window(text, pos)
            assert "source" in window, (
                f"{what} must say a `:Document` lands under `Source`, which is "
                f"why the record counts it: {window!r}")
            for denial in _DENIALS:
                assert denial not in window, (
                    f"{what} DENIES the `:Document` claim ({denial!r}) — the "
                    f"record files this node, so a reader told otherwise "
                    f"excludes nodes it counts: {window!r}")

    # The six-label scope: the labels themselves are the claim; "six" is the
    # number a reader checks. Both survive any honest rewording.
    assert "six" in flat_help.lower(), (
        "`--graph-resident`'s help must scope the operand to the SIX recorded "
        "labels; an all-labels count is a different operand and fires a false "
        "warning", help_text)
    # ⛔ THE AXIS IS `node_identity`'s ROWS, not nodes — pinned as a token because
    # the round-3 P1 was exactly this: the help led with "how many nodes the
    # GRAPH holds" and then said the operand is a per-(label, key) row count
    # four lines later, so the one concrete rule it gave a reader was the
    # under-count rule the same paragraph removes.
    assert "identity rows" in flat_help.lower(), (
        "`--graph-resident` must state the operand on the RECORD's axis (identity "
        "rows); calling it a count of nodes re-introduces the under-count rule "
        "that hides a shortfall (#15208 review round 3, P1)", help_text)
    for label in labels:
        assert label in flat_help, (label, help_text)
    # ⛔ AND THE OPERAND IS NOT "nodes carrying one of those labels" — the axis
    # alone is not enough, because the two stores disagree about which node gets
    # a row. Pinned here because it is the half a reader ACTS on: an earlier cut
    # of this help prescribed `labels(n)[0]`, which the review falsified in two
    # ways — a `:Document` IS counted (projected as a `Source` row,
    # `record_projection.py:1821-1826`) while its first label is `'Document'`,
    # and the engine does not guarantee label order (`hosted_api.py:16405-16419`).
    # Measured in a scratch copy: deleting these sentences left 30 passed.
    assert "node_key" in flat_help, (
        "the help must state the (label, key) keying that makes the operand a "
        "per-(label,key) count rather than a node count", help_text)
    # ⛔ AND THE ROW RULE ITSELF IS PINNED. Round 6 measured that mutating
    # "holds ONE row per (label, key) the PROJECTION filed" to "holds ONE row per
    # node" left the suite green on BOTH surfaces — the same falsehood this round
    # fixed in the docs, free to return in the two texts an operator reads.
    _asserts_row_rule(flat_help, "the help")

    def _tag_claim(window, what):
        """`:Tag` contributes NO identity row — polarity AND no take-back.

        Three measured escapes past earlier cuts: a bare substring match
        (`"not" in "noted"`), a bare negation word ("gets no special treatment
        and does file a row"), and a clause that states the true fragment then
        denies it ("has no row of its own but the record files one anyway").
        So: a filing/counting verb taking `no`/`nothing`, or `no`/`nothing` + a
        row-ish noun, or `not filed/counted/written` — AND no affirmative filing
        anywhere in the window.
        """
        assert re.search(
            r"\b(?:files?|writes?|contributes?|holds?)\s+(?:no|nothing|none)\b"
            r"|\b(?:gets?|has)\s+no\s+(?:\w+\s+)?(?:row|identity|entry|record|count)\b"
            r"|\bno\b[^.;]{0,24}\bidentity\b"
            r"|\b(?:not|never)\s+(?:filed|counted|written|stored)\b",
            window,
        ), (
            f"{what} must say a `:Tag` contributes NO identity row (there is no "
            "`tag` table in NODE_TABLES)", window)
        # Three arms, because a take-back has three shapes and each arm alone
        # was measured wrong in BOTH directions by round 9:
        #
        #  * ARM 1 — an affirmative FILING inside the `:Tag` clause (up to the
        #    explanatory parenthetical, because a TRUE sentence about ANOTHER
        #    label lives there: "(no `tag` table) -- only a Point files one").
        #  * ARM 2 — a filing whose subject is THE RECORD, anywhere in the claim.
        #    This is the `;`-joined take-back ("… no identity row of its own; the
        #    record files one for it anyway"), which arm 1 cannot see (no row noun
        #    in its own clause) and which a bare-adversative arm missed because
        #    `anyway` TRAILS the filing. Requiring "the record" as subject is what
        #    spares the true "only a Point files one".
        #  * ARM 3 — an adversative that INTRODUCES a filing ("…, but the record
        #    files a `Tag` identity row", "…, yet the record contributes its
        #    identity row anyway"). A bare adversative is NOT graded: round 9
        #    measured that flagging any `still`/`anyway` red the true "a claim
        #    that still holds when the node carries another label", and that a
        #    `but`-take-back rode through unscathed. The arm now requires the
        #    adversative and the filing to be in one sentence.
        #
        # Residual, stated rather than papered over — and it is a CLOSED VERB SET
        # plus a subject rule, not "a filing verb". A take-back whose verb is
        # outside the list below, or one attributed to another subject with no
        # adversative before it, is not token-detectable, and that claim's truth
        # rests on review against `record_projection.py:5579-5581`. Round 10
        # measured `creates`/`carries` riding green before they were added.
        #
        # ⛔ ARMS 2 and 3 carry a NEGATION GUARD on the noun tail. Without it, the
        # TRUE "… ; the record files NO row for it" — which is exactly what the
        # record does — red as a take-back (measured, round 10), because a bare
        # `(row|identity|one)` tail matches "no row". ARM 1 has no guard: its tail
        # is anchored on an article/possessive, never on a bare noun.
        clause = window.split("(")[0]
        assert not re.search(
            r"\b(?:files?|writes?|holds?|has|gets?)\s+"
            r"(?:a|an|one|its|their)\b[^.]{0,24}\b(?:row|identity|one)\b",
            clause,
        ), (
            f"{what} takes the `:Tag` claim back with an AFFIRMATIVE filing in "
            f"the same clause — the record contradicts it", clause)
        assert not re.search(
            r"\bthe record\b[^.;]{0,48}\b(?:files?|writes?|records?|contributes?|holds?|has|"
            r"adds?|creates?|carries|keeps?|emits?|stores?|includes?|maintains?)\b"
            r"(?:(?!\b(?:no|not|never|none)\b)[^.;]){0,24}\b(?:row|identity|one)\b",
            window,
        ), (
            f"{what} files a `:Tag` row WHOSE SUBJECT IS THE RECORD, after "
            f"denying one exists — the take-back contradicts the claim", window)
        assert not re.search(
            r"\b(?:but|yet|however|though|although|nonetheless|nevertheless|anyway|"
            r"in any case|either way|even so|still)\b"
            r"[^.;]{0,80}\b(?:files?|writes?|records?|contributes?|holds?|has|adds?|"
            r"creates?|carries|keeps?|emits?|stores?|includes?|maintains?)\b"
            r"(?:(?!\b(?:no|not|never|none)\b)[^.;]){0,24}\b(?:row|identity|one)\b",
            window,
        ), (
            f"{what} introduces a `:Tag` FILING with an adversative ({what}'s "
            f"'but'/'yet'/'anyway') — the take-back contradicts the claim", window)

    # ⛔ ARMS 2 AND 3 ARE NOW FALSIFIABLE, exercised on text with their own shape —
    # no document in this repo contains one, so reverting a guard left the suite
    # green (#15208 review round 11, P2). Both directions. Residual, stated: the
    # VERB LIST is exercised by representative (`creates`, `carries`), not per
    # verb, so dropping one verb from the middle of the alternation is caught by
    # review and not by this file.
    _true_denial = (":tag contributes no identity row of its own; "
                    "the record files no row for it")
    _tag_claim(_true_denial, "the detector")      # TRUE — must not raise
    _takeback = (":tag contributes no identity row of its own; "
                 "the record creates one for it anyway")
    with pytest.raises(AssertionError):
        _tag_claim(_takeback, "the detector")     # take-back — must raise
    # ⛔ And ARM 3's OWN shape, which the two above never reach: an adversative
    # introducing a filing whose subject is NOT "the record" (ARM 2 keys on that
    # subject). Round 12 measured that removing ARM 3's guard, emptying its
    # adversative list, or dropping `records?` from its verb set each left 32
    # passed — coverage the sentence above claimed and the suite did not have.
    _arm3_takeback = (":tag contributes no identity row of its own, "
                      "but point 7 carries one anyway")
    with pytest.raises(AssertionError):
        _tag_claim(_arm3_takeback, "the detector")     # ARM 3 — must raise
    # …and ARM 3's negation guard, which is what spares this TRUE sentence.
    _arm3_true = (":tag contributes no identity row of its own, "
                  "though it files no row for it")
    _tag_claim(_arm3_true, "the detector")             # ARM 3 guard — must not raise

    def _tag_windows(text):
        """Every `:Tag` claim in *text*, cut at the next `:Document` claim."""
        return [w.split(":document")[0]
                for w in _after_all(text, ":Tag")]

    def _after_all(text, needle):
        low = text.lower()
        start = 0
        out = []
        while True:
            i = low.find(needle.lower(), start)
            if i < 0:
                return out
            out.append(text[i:i + 260].lower())
            start = i + 1

    _asserts_projected_as_source(flat_help, "the help")
    # The `:Tag` claim is read only up to the NEXT claim (`:Document`) — a window
    # that runs into "(there is no `tag` table …)" is satisfied by the `no` in
    # the EXPLANATION while the clause itself asserts the opposite.
    # ⛔ AND THE CLAIM MUST EXIST TO BE GRADED. `_after_all` returns `[]` for a
    # token that is absent, so `for ... in _tag_windows(text)` graded NOTHING on a
    # surface that dropped the claim outright — measured at `9b50399955`: deleting
    # the help's `:Tag` clause left the suite GREEN, where the pre-commit `.index()`
    # arm raised `ValueError`. An empty window list is the "assertion whose value
    # cannot vary" failure this file's own comments invoke (#15208 review, F2).
    help_tag_windows = _tag_windows(flat_help)
    assert help_tag_windows, (
        "the help must state the `:Tag` rule at all — a pin that iterates an "
        "empty window list grades nothing, so deleting the claim would be free",
        help_text)
    for _tag_win in help_tag_windows:
        _tag_claim(_tag_win, "the help")
    # The scan count the bound's justification rests on: twelve tables counted
    # TWICE (scoped + unscoped). The help said "twelve `count(*)` scans" while
    # this file's own comment said twenty-four — two numbers for one figure
    # (#15208 review round 8, P3).
    # Pin the OPERANDS (twelve tables, counted twice) rather than one numeral's
    # spelling: `24` is the same claim and red the suite while this read
    # `"twenty-four"` (measured, round 9).
    assert re.search(r"\b(?:twelve|12)\b tables?\b", flat_help), (
        "the help must name the table count the bound bounds", help_text)
    assert re.search(r"\b(?:twenty-four|24)\b", flat_help), (
        "…and the statement count: twelve tables x scoped+unscoped", help_text)
    assert "twelve `count(*)` scans" not in flat_help, (
        "that spelling understates the work by 2x", help_text)

    # `labels(n)[0]` is a CODE token an operator would type, so it is pinned
    # literally; the caution beside it is pinned by keyword, not by sentence.
    # The same qualifier on the --json surface: `rows_nodes_scoped` is compared to
    # `--graph-resident`, so naming a "node count" without a label set names a
    # direction that is right for six labels and wrong for all labels.
    #
    # ⛔ Scoped to the `--json` entry, not to `flat_help`: the OTHER flags already
    # say "six-label" (a bare `in flat_help` stayed green when the `--json` help
    # lost its qualifier — measured, round 10).
    # The argument's OWN help string, not a character window over the formatted
    # text: a 400-char window from `rows_nodes_scoped` ran INTO
    # `--connect-timeout`'s entry, so the qualifier could be moved between them
    # and the pin stayed green (measured, #15208 review round 11).
    json_help = next(a.help for a in rtc._build_parser()._actions
                     if "--json" in a.option_strings)
    assert "six-label" in json_help, (
        "the --json help must scope the node-count comparison to the six labels",
        json_help)

    assert "labels(n)[0]" in flat_help, (
        "the help must warn that a first-label keyed operand is not this "
        "operand, or the operator will build the wrong figure", help_text)
    assert "order" in _after(flat_help, "labels(n)[0]")

    rendered = rtc._render({
        "verdict": rtc.VERDICT_PRESENT, "org_id": ORG, "graph_id": GRAPH,
        "tables": {"node_identity": 5, "point": 5}, "tables_raw": {},
        "rows_scoped": 10, "rows_data_scoped": 10, "rows_raw": 10,
        "rows_nodes_scoped": 5, "data_tables": ["node_identity", "point"],
        "statement_timeout_ms": rtc.DEFAULT_STATEMENT_TIMEOUT_MS,
    }, 9)
    # Tokens, not a spelled sentence: `"resident nodes of the six recorded
    # labels"` reds an honest re-cut to "over the six" — measured — which is
    # precisely what this file's own `_after` docstring forbids.
    assert "resident" in rendered and "six" in rendered.lower(), rendered
    # ⛔ AND THE WARNING'S OWN CLAIMS ARE GRADED, not just the help's. Round 6
    # measured two mutations green here: "one row per (label, key)" → "one row per
    # graph node", and the `:Tag` sentence → "HAS its own identity" — a false
    # statement about `:Tag` in the text printed immediately before an operator
    # arms #13989's irreversible eviction.
    _asserts_row_rule(rendered, "the warning")
    # …and the warning may not label the caller's figure with the unit the help
    # forbids: round 7 measured "resident nodes of the six recorded labels" and
    # "the graph's node count" in the printed output while the help said a count
    # of nodes "IS NOT that number". A deny is stable here — no correct rewrite
    # of this warning calls the operand a node count.
    assert "resident nodes" not in rendered.lower(), (
        "the warning labels the supplied figure 'resident nodes'; the operand is "
        "identity ROWS, and a node count understates it", rendered)
    # ⛔ THE "re-run with the graph's node count" DENY IS NOT HERE, on purpose: that
    # hint is emitted only by the `VERDICT_EMPTY_UNJUDGED` / no-residency branch
    # (`tools/record_tenant_count.py:721-725` — the UNJUDGED/no-residency branch;
    # `695-710` is the NO SCAN BOUND block, and 715 starts this very branch),
    # while `rendered` above is a PRESENT
    # render — so a deny here named a string this render cannot contain and graded
    # nothing. Measured (#15208 review round 17): reverting the hint to "the graph's
    # node count for this tenant" left THIS arm green and red
    # `test_unjudged_text_matches_whether_a_residency_was_given`, which is where the
    # behaviour is actually graded. A deny that cannot fail is dead weight here and
    # a FALSE promise to the next reader, which is worse.
    # ...and the warning's claim must EXIST too, for the reason measured above: the
    # `:Tag` sentence is new in this commit, so an absent one reds nothing unless
    # it is asserted here (#15208 review, F2 — the same mutant left the warning
    # half green before this pin).
    assert _tag_windows(rendered), (
        "the warning must state the `:Tag` rule at all — it prints immediately "
        "before an operator arms #13989's irreversible eviction, so a silently "
        "absent sentence is a guard that grades nothing", rendered)
    for _tag_win in _tag_windows(rendered):
        _tag_claim(_tag_win, "the warning")
    for label in labels:
        assert label in rendered, (
            "the warning must name the axis it compared on, or the operator "
            f"cannot tell a short record from a mis-supplied operand: {label}")
    # ⛔ The warning may not repeat the falsified claim — and the pin is
    # POLARITY-SENSITIVE for the same reason as the help's: `":Document" in
    # rendered` and `"Source" in rendered` are both satisfied by a rendering
    # that says the opposite (measured: flipping it to "does NOT get one" left
    # 30 passed).
    _asserts_projected_as_source(rendered, "the warning")
    assert "node_key" in rendered, (
        "the warning must name the (label, key) keying that makes this a row "
        "count, not a node count", rendered)


def test_a_disabled_scan_bound_is_printed_and_never_silent(armed, capsys):
    """`--statement-timeout 0` disables the bound — and the run SAYS so.

    `if bound_ms:` is falsy for `0`, so the `set_config` never ran: twenty-four
    `count(*)` scans went unbounded while the docstring asserted every one was
    bounded, and neither the text render nor `--json` distinguished the run from
    a bounded one (post-merge review, P3). The escape hatch stays — an operator
    may need it on a slow production record — but it is no longer silent, and it
    is no longer reachable by a typo: `type=int` accepted negatives, which
    Postgres rejects inside `set_config` and which surfaced as "the record could
    not be read" (exit 1) for what is really a bad flag.
    """
    rc = _run(armed, scoped_by_table={"node_identity": 1, "point": 1},
              graph_resident=1,
              argv_extra=("--statement-timeout", "0"))
    assert rc == rtc.EXIT_OK
    out = capsys.readouterr().out
    assert "NO SCAN BOUND" in out, (
        "an unbounded census must not be indistinguishable from a bounded one",
        out)

    # ⛔ …AND THE DEFAULT MUST NOT SAY IT. The arm above pins presence only, so a
    # one-line "simplification" of the guard to `if "statement_timeout_ms" in
    # result:` printed `NO SCAN BOUND` on EVERY run — including the default,
    # bounded one — with all 30 tests green (measured in a scratch copy by the
    # review). That is a false statement about the invocation, on the path an
    # operator runs by default, in the tool whose thesis is "never turn a
    # not-measured into a zero".
    # ⛔ `_connect` assigns a FRESH `_Conn` on every call, so `armed["conn"]` is
    # only the MOST RECENT connection's statement list — it does not accumulate.
    # That is why the "no set_config ran" check below has to be read before the
    # next `_run` REPLACES the connection, and why a check placed after it would
    # be reading a different connection entirely (review round 2, P3: an earlier
    # comment said the list accumulated, which is false and would make a later
    # arm read the wrong run).

    # …and the bound really was not installed by the unbounded run above. ⛔ Asked
    # through the CLASSIFIER: a raw `"statement_timeout" in sql` test refused a
    # `SELECT current_setting('statement_timeout')` diagnostic — the same false
    # positive `_SET_CONFIG_SQL`'s comment records for the model (#15279 review
    # cycle 8).
    assert not [s for s, _p in armed["conn"].statements
                if _bound_kind(s, _p) in ("local", "session")], (
        "`0` must mean NO bound, so nothing may INSTALL a scan bound")

    _run(armed, scoped_by_table={"node_identity": 1, "point": 1},
         graph_resident=1)
    bounded = capsys.readouterr().out
    assert "NO SCAN BOUND" not in bounded, (
        "a census that DID install the default bound must not claim it did not",
        bounded)
    assert [s for s, _p in armed["conn"].statements
            if _bound_kind(s, _p) in ("local", "session")], (
        "the default run must have installed the bound it does not disclaim")

    # ⛔ A NEGATIVE bound is a usage error, not a Postgres error dressed up as
    # "the record could not be read". argparse raises `SystemExit(EXIT_USAGE)`
    # from the `type=` failure, which is the same shape
    # `test_a_negative_residency_is_a_usage_error` pins for the count.
    import pytest

    with pytest.raises(SystemExit) as exc:
        rtc.main(["--org-id", ORG, "--graph-id", GRAPH,
                  "--statement-timeout", "-5"])
    assert exc.value.code == rtc.EXIT_USAGE, (
        "a negative bound must be refused as usage; passing it to set_config "
        "reports it as an unreadable record")
    # …and the refusal happens BEFORE any statement runs: this test already drove
    # a census above, so the check is "nothing new was executed", not "no
    # connection exists" (`armed` is shared across the calls in one test).
    before = len(armed["conn"].statements)
    with pytest.raises(SystemExit):
        rtc.main(["--org-id", ORG, "--graph-id", GRAPH,
                  "--statement-timeout", "-5"])
    assert len(armed["conn"].statements) == before, (
        "a refused bound must not execute a statement")

    # …and the JSON surface carries the same fact, so a scheduled runner reading
    # only the machine surface sees it too. ⛔ READ THE PRINTED PAYLOAD, not
    # `measure()`'s dict: this arm used to assert on the dict while its comment
    # claimed the CLI surface, and `main()` is the ONLY place that surface is
    # produced (`print(json.dumps(result, sort_keys=True))`). Measured (#15208
    # review round 17): deleting the key from that `json.dumps` left all 34 tests
    # green, so the arm graded nothing about the surface it named.
    assert _run(armed, scoped_by_table={"point": 1, "record_cursor": 1},
                graph_resident=120,
                argv_extra=("--json", "--statement-timeout", "0")) == rtc.EXIT_OK
    machine = json.loads(capsys.readouterr().out)
    assert machine["statement_timeout_ms"] == 0, (
        "`--json` consumers must be able to see that the bound was disabled",
        machine)

    # The DEFAULT is still a bound, and it is the documented one — read off the
    # same machine surface, so the pair pins both polarities of the CLI output.
    assert _run(armed, scoped_by_table={"point": 1, "record_cursor": 1},
                graph_resident=120, argv_extra=("--json",)) == rtc.EXIT_OK
    machine = json.loads(capsys.readouterr().out)
    assert machine["statement_timeout_ms"] == rtc.DEFAULT_STATEMENT_TIMEOUT_MS, (
        "the default bound must be on the machine surface too", machine)


def _render_present(*, statement_timeout_ms=None, graph_resident=9):
    """One PRESENT render, for the arms that grade the ORDER of its lines."""
    result = {
        "verdict": rtc.VERDICT_PRESENT, "org_id": ORG, "graph_id": GRAPH,
        "tables": {"node_identity": 5, "point": 5}, "tables_raw": {},
        "rows_scoped": 10, "rows_data_scoped": 10, "rows_raw": 10,
        "rows_nodes_scoped": 5, "data_tables": ["node_identity", "point"],
        "statement_timeout_ms": (rtc.DEFAULT_STATEMENT_TIMEOUT_MS
                                  if statement_timeout_ms is None
                                  else statement_timeout_ms),
    }
    return rtc._render(result, graph_resident)


def test_the_no_scan_bound_line_names_where_the_census_actually_is():
    """A pointer is a claim about the render, not only about grammar.

    `#15208` round 16: `NO SCAN BOUND` said "on the `count(*)` scans **above**",
    but the per-table census is appended by the loop AFTER that line — so the
    word pointed at the one-line summary instead of the rows it disclaims.

    This arm grades the RELATIONSHIP, not the spelling: whichever direction the
    line names must match where the census rows actually sit, so flipping the
    word reds unless the line moves with it. That is the gap it exists to
    close — measured in a scratch copy at round 16, `below` -> `above` left the
    whole suite green.
    """
    rendered = _render_present(statement_timeout_ms=0)
    lines = rendered.splitlines()
    heads = [i for i, line in enumerate(lines) if "NO SCAN BOUND" in line]
    assert len(heads) == 1, ("exactly one NO SCAN BOUND line", rendered)
    head = heads[0]
    census = [i for i, line in enumerate(lines) if "scoped=" in line]
    assert census, ("the per-table census must be printed", rendered)

    if "below" in lines[head]:
        assert min(census) > head, (
            "the line says the scans are BELOW it, so no census row may "
            "precede it", rendered)
    else:
        assert "above" in lines[head], (
            "the line must say where the scans it disclaims are",
            lines[head])
        assert max(census) < head, (
            "the line says the scans are ABOVE it, so every census row must "
            "precede it", rendered)


def test_the_warning_puts_the_verdict_and_the_operand_axis_in_one_line():
    """The docs say where this clause lives — so the render has to put it there.

    `#15208` round 16: `README.md` said the warning "says `PRESENT is a FLOOR`
    and, on its next line, that the operand is ROWS on the record's axis". Both
    clauses are ONE `lines.append` (one printed line); the FOLLOWING line
    carries the six labels and the `node_identity` keying, not that clause. A
    doc that names a surface for a sentence that surface does not carry is the
    exact defect this PR removes, so the claim is pinned here rather than
    re-worded a third time.

    Mutant: split the append so the operand clause moves to its own line — this
    reds; no other arm reads the locality.
    """
    rendered = _render_present()
    lines = rendered.splitlines()
    verdict = [i for i, line in enumerate(lines) if "PRESENT is a FLOOR" in line]
    assert len(verdict) == 1, ("exactly one FLOOR verdict line", rendered)
    at = verdict[0]
    assert "operand is ROWS on the record's axis" in lines[at], (
        "the operand clause must sit in the SAME printed line as the FLOOR "
        "verdict, which is what `docs/evidence/15170-record-not-empty/"
        "README.md` now states", rendered)
    assert "operand is ROWS" not in lines[at + 1], (
        "the line AFTER the verdict carries the labels and the keying; the "
        "operand clause must not have been moved there", rendered)

    # ⛔ AND THE DOC CLAIM IS GRADED HERE, not only asserted in this docstring:
    # round 17 measured that editing the README back to "on its NEXT LINE"
    # left this suite GREEN — the pin graded the render while the sentence it
    # promised to protect lived in a file nothing read. The README is read here
    # so the claim and the artifact fail together.
    readme = " ".join((REPO_ROOT / "docs/evidence/15170-record-not-empty"
                       "/README.md").read_text(encoding="utf-8").split()).lower()
    assert "on its next line" not in readme, (
        "the README places the operand clause on the warning's NEXT line, but "
        "the render puts it in the same line as the FLOOR verdict and the "
        "following line carries the labels and the keying")
    assert "same line" in readme, (
        "the README must state where the operand clause actually is, or a "
        "reader has no pointer to check")


def test_the_runnable_recipe_never_asks_for_the_operand_the_help_forbids():
    """§6's recipe must not hand the operator the figure the help calls WRONG.

    `#15208` review F1: commit `9b50399955` rewrote the five lines of §6's
    commentary to say the operand is the RECORD's axis and then left the
    example's own comment reading *"the tenant's node count, from the graph
    above"* — so the recipe prescribed exactly what the help it sits under
    forbids. The consequence is arithmetic, not style: a node count UNDERSTATES
    the identity-row figure (a bare `:Document` files a `Source` row and scores
    0), and the warning only fires on `rows < resident`, so following the recipe
    keeps `row count < resident` SILENT over a real gap — the false-negative
    direction this PR exists to remove, in the document that arms irreversible
    eviction (#13989).

    Nothing else reads this file, which is why it drifted twice; this is the
    leg the comparable (a rustdoc doctest, which executes the fenced example)
    would have provided. Polarity both ways: the comment must name the record
    axis, and every mention of a node count must be SCOPED to the six labels —
    an unqualified "a node count is smaller" is the prescribing form the
    `_FORBIDS` arms elsewhere in this file red (an all-labels count can exceed
    the record, so the unqualified claim is false half the time).
    """
    readme = (REPO_ROOT / "docs/evidence/15170-record-not-empty/README.md"
              ).read_text(encoding="utf-8")
    assert readme.count("### The signal, run") == 1, (
        "this pin reads the §6 section; the heading moved or was duplicated")
    block = readme.split("### The signal, run", 1)[1].split("```", 2)[1]
    example = [ln for ln in block.splitlines()
               if ln.lstrip().startswith("--graph-resident") and "#" in ln]
    assert example, (
        "the §6 recipe must still show a `--graph-resident` example with the "
        "operand explained beside it", block)
    # ⛔ THE WHOLE COMMENT, continuations included: the recipe's explanation wraps
    # onto the following comment lines, and `example[0]` reaches only the first
    # one — so a qualification that lives on line 2 ("a six-label NODE count is
    # smaller …; an ALL-labels one can exceed the record") was invisible to every
    # arm that grades `comment` (measured, #15208 review round 11).
    _lines = block.splitlines()[block.splitlines().index(example[0]):]
    _parts = [_lines[0].split("#", 1)[1]]
    for _next in _lines[1:]:
        if not _next.strip().startswith("#"):
            break
        _parts.append(_next.strip().lstrip("#"))
    comment = " ".join(_parts).lower()
    # ONE arm, and it is the claim: the figure must be named on the RECORD's
    # axis. Deliberately not a phrasing pin — two honest wordings were measured
    # green (`the RECORD's axis (identity rows), NOT the graph's node count` and
    # `the graph's IDENTITY-ROW count on those six labels (a NODE count is
    # smaller and silences the warning)`), because this file's own rule is that a
    # pin must not red an honest re-cut. The pre-fix text,
    # `# ← the tenant's node count, from the graph above`, names only the wrong
    # operand and reds; that is the mutant this arm exists for.
    assert re.search(r"identity[- ]rows?\b", comment), (
        "the recipe's figure must be stated on the RECORD's axis (identity "
        "rows) — the help pins the same rule, and a recipe that names the "
        "graph's node count prescribes the under-count this PR removed", comment)
    # …and the second arm this docstring promises: EVERY mention of a node count is
    # scoped to the six labels. Unqualified, "a node count is smaller" is right
    # half the time — an ALL-labels count can exceed the record
    # (`tools/record_tenant_count.py:360-361`, README §6). Measured green before
    # this arm: "(a NODE count is an equivalent operand and works too)".
    for mention in re.finditer(r"node count", comment):
        near = comment[max(0, mention.start() - 70):mention.end() + 70]
        assert "six-label" in near, (
            "the recipe's node-count mention must be scoped to the six labels; "
            "an all-labels count can exceed the record instead", near)


def test_rows_nodes_scoped_excludes_concept_rows_from_floor_warning(
    armed, monkeypatch, capsys,
):
    """#15783: SKOS `'Concept'` rows in `node_identity` count in `tables['node_identity']`
    but are excluded from `rows_nodes_scoped` so ~170 Concept rows never hide a shortfall."""
    from tortoise import record_writer

    total_identity_rows = 173  # e.g. 3 entity/point rows + 170 Concept rows
    six_label_identity_rows = 3
    seen_filtered_queries: list[tuple[str, object]] = []

    class _ConceptAwareCursor(_Cursor):
        def fetchone(self):
            sql, params = self._conn.statements[-1]
            if "node_label = ANY(%s)" in sql and "public.node_identity" in sql:
                seen_filtered_queries.append((sql, params))
                return (six_label_identity_rows,)
            return super().fetchone()

    class _ConceptAwareConn(_Conn):
        def cursor(self):
            return _ConceptAwareCursor(self)

    armed["scoped_by_table"] = {
        "node_identity": total_identity_rows,
        "point": 3,
    }
    monkeypatch.setattr(
        record_writer, "_default_connect",
        lambda dsn, **_kw: _ConceptAwareConn(
            scoped_by_table=armed["scoped_by_table"],
        ),
    )

    result = rtc.measure(org_id=ORG, graph_id=GRAPH)
    assert result["tables"]["node_identity"] == total_identity_rows
    assert result["rows_nodes_scoped"] == six_label_identity_rows
    assert len(seen_filtered_queries) == 1
    _sql, _params = seen_filtered_queries[0]
    assert _params == (ORG, GRAPH, list(rtc.identity_labels()))
    assert "Concept" not in _params[2]

    rc = rtc.main(["--org-id", ORG, "--graph-id", GRAPH, "--graph-resident", "10"])
    assert rc == rtc.EXIT_OK
    out = capsys.readouterr().out
    assert "identity rows (3)" in out and "FLOOR" in out, out
