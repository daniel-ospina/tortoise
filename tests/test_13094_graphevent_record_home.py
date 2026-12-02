"""#13094 steps 1–2 — the change feed's RECORD HOME, and the mirrored write.

WHAT THIS FILE PINS, AND WHY EACH PIN IS THE ONE THAT MATTERS
=============================================================
`#13094`'s remaining-scope comment (7065026251) orders the store re-home as six
steps, *each shippable*: (1) a record home that is not a projection, (2) mirror
the writes first — reads stay on the graph — (3) a backfill + cutover + strip
verb gated on a MEASURED coverage census, (4) re-point the maintenance readers,
(5) prove it on a tenant, (6) the falsifiers. **This change ships 1 and 2.** The
graph is still the authority at this head, `read_after` is untouched, nothing is
deleted, and no reader can regress — so these pins are about the three ways the
shipped half could be wrong:

* **THE GRAPH MUST NOT DEPEND ON THE RECORD.** The mirror runs on the emit path
  of a mutation that has already landed. A mirror fault that could fail the
  append, or that could be reported as a LOST event, would be a durability
  regression shipped under a storage ticket. Two pins drive a broken mirror
  through the REAL `append_event` and assert the graph row landed and the return
  is `True` (`test_the_graph_row_lands_and_the_append_succeeds_when_the_mirror_…`),
  and one asserts an UNARMED deployment issues no record statement at all.
* **A HOLE MUST BE VISIBLE.** An armed mirror that cannot write is a refusal,
  never a silent skip: it is counted in `deficits()` and it makes the coverage
  census report the tenant ``short``. ``no_verdict`` — the empty-record /
  empty-graph / short-walk cases — is deliberately NOT ``short``: reporting a
  mis-typed tenant as a shortfall sends an operator to backfill a record that
  was never asked for, which is the defect `tools/graphevent_home.py superset`
  already carries.
* **THE HOME MUST NOT BECOME A PROJECTION.** `#4664` says a rebuild does not
  replay `:GraphEvent` rows: it comes back EMPTY and carries only the watermark.
  Registering the home in `NODE_TABLES` (or in `node_identity`'s label CHECK)
  would make a record-sourced rebuild RESURRECT the shape — the exact failure the
  issue's §4 refusal is about. That is pinned as an executable invariant here,
  not left in a paragraph.

THE DSN GATE. The legs marked LIVE need `TEST_RECORD_DB_URI` — the record's own
Postgres, provisioned by the CI job `test-record-postgres` (which makes it a
SUPERUSER; the app-role connection is what `scope_connection` requires). They are
skipped locally and REDS-by-skip on that job's own leg gate if it ever stops
arming the DSN. Locally, run them against a throwaway `postgres:16` container
with the record migrations applied (`tests/test_9078…::_ensure_record_schema`).
"""
from __future__ import annotations

import ast
import decimal
import hashlib
import json
import os
import re
import uuid
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

import pytest

from tortoise import event_record as er
from tortoise import event_store

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATION = REPO_ROOT / "supabase" / "migrations" / "20261201000001_record_graph_event.sql"

HAS_RECORD_DB = os.environ.get("TEST_RECORD_DB_URI")


# ── Fixtures and doubles ────────────────────────────────────────────────────
class _Rows:
    def __init__(self, rows):
        self.result_set = rows


class _FakeGraph:
    """The smallest `proj.g` `append_event` can run against.

    Records every statement it is handed, answers the `event_id` pre-check with
    "no such row" and everything else with an empty result — so "did the graph
    write happen" is a question about THIS list, not about a connection.
    """

    def __init__(self):
        self.queries: list[tuple[str, dict | None]] = []

    def query(self, cypher, params=None, timeout=None):
        self.queries.append((cypher, params))
        if "RETURN count(e)" in cypher:
            return _Rows([[0]])
        return _Rows([])

    @property
    def creates(self):
        return [c for c, _p in self.queries if c.lstrip().startswith("CREATE (e:GraphEvent")]


def _proj(graph: str = "grapph-event") -> SimpleNamespace:
    fake = _FakeGraph()
    proj = SimpleNamespace(graph_name=graph, _path=f"/tmp/{graph}.db", _host=None,
                           db=None, g=fake)
    # The DDL is not this file's subject, and re-running it per leg would make
    # every pin depend on FalkorDB's constraint behaviour.
    setattr(proj, event_store._SCHEMA_ATTR, True)
    return proj


class _Cursor:
    def __init__(self, owner, rowcount=1):
        self._owner = owner
        self.rowcount = rowcount
        self._last: tuple | None = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._owner.statements.append((sql, params))
        self._last = params
        fail_insert = getattr(self._owner, "fail_insert", None)
        if fail_insert is not None and sql.lstrip().upper().startswith("INSERT"):
            raise fail_insert
        if (getattr(self._owner, "fail_cleanup", False)
                and sql.startswith(("ROLLBACK TO SAVEPOINT", "RELEASE SAVEPOINT"))):
            raise RuntimeError("the savepoint cleanup could not be issued")
        if "set_config('app.current_org_id'" in sql and params:
            self._owner.tenant = params[0]

    def fetchone(self):
        # The tenant-scope prologue reads the GUC back and the role's posture in
        # ONE row (`record_projection._apply_tenant_scope`), so the double has to
        # answer it or every mirror leg would fail on a seam this file is not
        # about. `bypassing=False` is the production shape: the mirror's DSN is
        # the record's app role, which `scope_connection` REQUIRES to be
        # non-bypassing. The tenant comes from the LAST `set_config`, not from the
        # last statement's parameters (that one carries the table list).
        #
        # The AGGREGATE door asks a different question through the same method, so
        # the double answers by STATEMENT — without that dispatch a `record_span` leg
        # dies on the posture row's 2-tuple (`ValueError: not enough values to unpack
        # (expected 3, got 2)`, measured) instead of reading its aggregate.
        sql = self._owner.statements[-1][0] if self._owner.statements else ""
        if sql.startswith("SELECT count(*), max(seq), min(seq)"):
            return self._owner.span
        return (self._owner.tenant, False)

    def fetchall(self):
        return list(self._owner.rows)


class _FakeRecord:
    """An injected `connect` seam: it records the statements the mirror issues."""

    def __init__(self, *, rowcount=1, rows=None, fail_with=None,
                 span=(0, None, None), autocommit=False, fail_cleanup=False,
                 fail_insert=None):
        self.statements: list[tuple[str, tuple]] = []
        self.rows = list(rows or [])
        self.rowcount = rowcount
        self.fail_with = fail_with
        #: ⛔ A CURSOR THAT CANNOT BE HAD IS NOT A STATEMENT THAT FAILED (round-4
        #: review, P3). `fail_with` raises on `conn.cursor()`, which is what the TENANT
        #: SCOPE does first, so a leg meaning "the INSERT was refused" must fail on the
        #: INSERT itself — `fail_insert` does, and the stage it produces is `insert`.
        self.fail_insert = fail_insert
        self.span = span
        self.autocommit = autocommit
        self.fail_cleanup = fail_cleanup
        self.committed = 0
        self.rolled_back = 0
        self.closed = 0
        self.tenant = None

    def cursor(self):
        if self.fail_with is not None:
            raise self.fail_with
        return _Cursor(self, self.rowcount)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1

    def close(self):
        self.closed += 1


@pytest.fixture(autouse=True)
def _clean_mirror_state(monkeypatch):
    """No ambient arming, no carried deficits, per test.

    The env half is cleared because a lane configured the way the runbook says
    (a record DSN, the single-tenant pair) would otherwise arm the mirror under
    every pin in this file — the same hermeticity `tests/test_9078…` states for
    the four arming keys.
    """
    from tortoise import record_writer as rw

    for name in (er.MIRROR_ENV, rw.RECORD_DSN_ENV, rw.RECORD_ORG_ENV,
                 rw.RECORD_GRAPH_ENV, rw.RECORD_SINGLE_TENANT_ENV):
        monkeypatch.delenv(name, raising=False)
    er.clear_deficits()
    yield
    er.clear_deficits()


def _arm(monkeypatch, *, dsn="postgresql://u:p@127.0.0.1:5432/record",
         tenant=("org-13094", "graph-13094")):
    monkeypatch.setenv(er.MIRROR_ENV, "1")
    if dsn is not None:
        monkeypatch.setenv("TORTOISE_RECORD_DSN", dsn)
    if tenant is not None:
        from tortoise.record_writer import use_record_tenant

        return use_record_tenant(*tenant)
    return _no_scope()


class _no_scope:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


# ════════════════════════════════════════════════════════════════════════════
# 1. Arming: OFF by default, and unarmed costs nothing at all
# ════════════════════════════════════════════════════════════════════════════
def test_the_mirror_is_off_by_default_at_every_spelling_that_is_not_truthy(monkeypatch):
    """The recorded env contract (V1 truthy set), read through the ONE resolver.

    A default-ON knob would arm a write cost on every deployment that upgraded
    without asking, which is the §2.0 rule ("capture stays byte-identical for
    every deployment that has not armed the record") applied to this home.
    """
    assert er.mirror_armed(env={}) is False
    for garbage in ("", "  ", "0", "false", "no", "off", "maybe", "2"):
        assert er.mirror_armed(env={er.MIRROR_ENV: garbage}) is False, garbage
    for truthy in ("1", "true", "TRUE", "yes", "on"):
        assert er.mirror_armed(env={er.MIRROR_ENV: truthy}) is True, truthy


def test_an_unarmed_append_opens_no_record_connection_and_issues_no_statement(monkeypatch):
    """Byte-identical means byte-identical: not "one cheap connect"."""
    opened = []

    def boom(dsn):  # pragma: no cover - the assertion is that it is never called
        opened.append(dsn)
        raise AssertionError("an unarmed deployment must not touch the record")

    monkeypatch.setattr("tortoise.record_writer._default_connect", boom)
    proj = _proj()
    assert event_store.append_event(proj, 1, "PointAdded", {"id": "p1"}, "ev-unarmed") is True
    assert len(proj.g.creates) == 1, "the graph write is the only write"
    assert opened == [], "the record was contacted by an unarmed deployment"
    assert er.deficits() == [], "an unarmed mirror records no deficit"


def test_the_mirror_event_door_itself_is_shut_when_unarmed(monkeypatch):
    """The DOOR'S own arming short-circuit, driven directly through its `env=` seam.

    `append_event`'s producer path guards the mirror twice — `event_store._mirror_append`
    re-checks the flag before it calls this door — so a pin that only walks the producer
    cannot tell a shut door from a caller that never knocked. MEASURED: delete lines
    `if not mirror_armed(env=env): return MirrorOutcome(NOT_ARMED)` from
    `event_record.mirror_event` and every other test in this file stays green — the
    mutant reads 51 passed, 4 skipped, 1 failed (this row) against a 52 passed, 4 skipped
    baseline at this head — i.e. the door could lose its gate silently, and an unarmed
    deployment would start opening record connections. (An earlier cut of this docstring
    quoted `73 passed, 6 skipped`, which this file cannot produce: it collects 56 tests.
    The figure was carried from another measurement and is replaced by the one above,
    re-run at this head — the same carried-number class this commit exists to correct.)

    The `env=` seam exists so the door is reachable without ambient env; the second leg
    pins the seam ITSELF (an injected env that is truthy must reach the door, not just the
    helper), so this test cannot be satisfied by a door that ignores its argument.
    """
    dsn = "postgresql://u:p@127.0.0.1:5432/record"
    monkeypatch.setenv("TORTOISE_RECORD_DSN", dsn)
    contacted: list[str] = []

    def spy(where):
        contacted.append(where)
        raise AssertionError("an unarmed door must not open the record")

    def door(environment):
        return er.mirror_event(1, "PointAdded", "ev-door", {"a": 1},
                               ts="2026-12-01T00:00:00+00:00",
                               tenant=("org-13094", "graph-13094"),
                               env=environment, connect=spy)

    unarmed = door({})
    assert unarmed.status == er.NOT_ARMED, (
        f"the door ran with the mirror unarmed: {unarmed}")
    assert contacted == [], "an unarmed door opened a record connection"
    assert er.deficits() == [], "an unarmed door is not a deficit"

    armed = door({er.MIRROR_ENV: "1"})
    assert contacted == [dsn], "the env seam never reached the door's own arming check"
    assert armed.status == er.REFUSED and armed.refusal == "connect", (
        f"the armed door did not reach the connect seam: {armed}")


def test_an_armed_mirror_without_a_dsn_is_named_unarmed_not_silently_skipped(monkeypatch):
    """The flag alone is not enough, and the refusal NAMES which half is missing."""
    with _arm(monkeypatch, dsn=None):
        outcome = er.mirror_event(1, "PointAdded", "ev-1", {"a": 1},
                                  ts="2026-12-01T00:00:00+00:00")
    assert outcome.status == er.REFUSED
    assert outcome.refusal == "unarmed"
    assert "TORTOISE_RECORD_DSN" in (outcome.detail or ""), (
        "an operator must be told WHICH variable is missing, not that the mirror "
        "declined")
    recorded = er.deficits()
    assert len(recorded) == 1 and recorded[0]["stage"] == "unarmed"


def test_an_armed_mirror_without_a_tenant_refuses_rather_than_guessing(monkeypatch):
    """The tenant is never inferred from the graph's name.

    `:GraphEvent`'s namespace IS the org partition in the graph, which makes it
    tempting to file the record row under the graph's own name — and it is the
    `#9192` shape: a process-global answer files tenant A's rows under tenant B,
    well-formed and FK-satisfied. The mirror refuses instead.
    """
    with _arm(monkeypatch, tenant=None):
        outcome = er.mirror_event(1, "PointAdded", "ev-2", {"a": 1},
                                  ts="2026-12-01T00:00:00+00:00")
    assert outcome.status == er.REFUSED
    assert outcome.refusal == "no_tenant"


def test_a_half_configured_tenant_pair_is_not_a_tenant(monkeypatch):
    """`("org", "")` is refused, not completed — the seam's own admissibility test."""
    monkeypatch.setenv(er.MIRROR_ENV, "1")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://u:p@127.0.0.1:5432/r")
    from tortoise import record_writer as rw

    monkeypatch.setenv(rw.RECORD_SINGLE_TENANT_ENV, "1")
    monkeypatch.setenv(rw.RECORD_ORG_ENV, "org-13094")
    outcome = er.mirror_event(1, "PointAdded", "ev-3", {}, ts="2026-12-01T00:00:00+00:00")
    assert outcome.status == er.REFUSED and outcome.refusal == "no_tenant"


def test_a_mirror_missing_both_a_tenant_and_a_dsn_names_the_tenant_first(monkeypatch):
    """P3 (round 14, finding 2): the deficit names have a FIXED precedence.

    `.env.example` maps each missing half to its own deficit name, and that map is
    only precise if a box missing TWO things reports one of them predictably.
    `mirror_event` resolves the tenant before it reads the DSN
    (`event_record.py:290-306`), so an armed mirror with neither reports
    `no_tenant` — NOT `unarmed`.

    This is pinned because the operator surface can say otherwise and stay green:
    that is exactly how finding 2's reversed mapping survived a review round (no
    assertion read the mapping). Reversing the two reads in `mirror_event` reddens
    this row, which is what makes the prose a statement about the code.
    """
    with _arm(monkeypatch, dsn=None, tenant=None):
        outcome = er.mirror_event(1, "PointAdded", "ev-precedence", {"a": 1},
                                  ts="2026-12-01T00:00:00+00:00")
    assert outcome.status == er.REFUSED
    assert outcome.refusal == "no_tenant", (
        "the tenant is resolved BEFORE the DSN, so a box missing both is "
        "`no_tenant`; naming `unarmed` here would send the operator to the wrong "
        "variable, which is finding 2's defect one precedence step over")
    recorded = er.deficits()
    assert len(recorded) == 1 and recorded[0]["stage"] == "no_tenant"


def test_an_armed_mirror_with_a_malformed_dsn_names_malformed_dsn_not_unarmed(
        monkeypatch):
    """The third name in `.env.example`'s mapping: SET-but-unusable is not MISSING.

    The precedence row above pins which name wins when TWO things are missing;
    this pins the name a DSN gets when it is PRESENT and wrong. `record_dsn()`
    returns `None` for an absent/blank value and RAISES `RecordWriteError` for a
    configured-but-unusable one (wrong scheme, whitespace, no host), and
    `mirror_event` files those two outcomes under different stages
    (`event_record.py:300-306`). Calling a misconfigured DSN `unarmed` would send
    an operator to a variable that is set — the same wrong-variable defect the
    precedence row exists to prevent, one branch over — and `.env.example`'s
    paragraph claims the distinction outright, so it must be a statement about
    the code rather than a comment. Swapping `"malformed_dsn"` for `"unarmed"`
    in that except-branch reddens this row and nothing else.
    """
    with _arm(monkeypatch, dsn="mysql://u:p@127.0.0.1:3306/record"):
        outcome = er.mirror_event(1, "PointAdded", "ev-malformed", {"a": 1},
                                  ts="2026-12-01T00:00:00+00:00")
    assert outcome.status == er.REFUSED
    assert outcome.refusal == "malformed_dsn", (
        "a DSN that is SET but unusable is `malformed_dsn`; `unarmed` would tell "
        "the operator a variable is missing while it is present and wrong")
    detail = outcome.detail or ""
    assert "TORTOISE_RECORD_DSN" in detail, (
        "the refusal must name the variable to fix, not the mirror's decline")
    assert "127.0.0.1" not in detail and "mysql" not in detail.split("must start")[0], (
        "a refused DSN is secret material: the detail may carry its fingerprint "
        "and the required scheme, never the value")
    recorded = er.deficits()
    assert len(recorded) == 1 and recorded[0]["stage"] == "malformed_dsn"


# ════════════════════════════════════════════════════════════════════════════
# 2. The mirror's row: five node properties, in the store's own identity order
# ════════════════════════════════════════════════════════════════════════════
def test_a_mirror_row_carries_the_five_node_properties_field_for_field(monkeypatch):
    """`seq`, `ts`, `type`, `event_id`, `payload` — the node's own names.

    The issue asks for a MIRROR, so a reader must be able to compare the two
    populations without a mapping table: the columns are spelled as the node's
    properties are, and the payload is the same JSON the graph holds.
    """
    record = _FakeRecord()
    with _arm(monkeypatch):
        outcome = er.mirror_event(
            7, "PointAdded", "ev-7", {"id": "p7", "note": "ñ"},
            ts="2026-12-01T00:00:00+00:00", connect=lambda _dsn: record)
    assert outcome.status == er.MIRRORED
    # Three statements: the tenant-scope prologue (GUC + posture), then the
    # INSERT. The prologue is asserted because its ABSENCE is what a real
    # Postgres caught — `new row violates row-level security policy`.
    assert len(record.statements) == 3, [s[0][:40] for s in record.statements]
    assert "set_config('app.current_org_id'" in record.statements[0][0]
    sql, params = record.statements[-1]
    assert sql == er.INSERT_SQL
    assert params == ("org-13094", "graph-13094", 7,
                      "2026-12-01T00:00:00+00:00", "PointAdded", "ev-7",
                      json.dumps({"id": "p7", "note": "ñ"}, ensure_ascii=False))
    assert record.committed == 1, "the record's own transaction is committed here"
    assert record.closed == 1, "a handle this seam opened is handed back"


def test_the_insert_is_idempotent_on_the_stores_own_identity(monkeypatch):
    """`event_id` is the store's dedupe key, so a retry is a DUPLICATE not an error.

    `ON CONFLICT ... DO NOTHING` is what makes that true in ONE statement: the
    mirror never needs the graph's read-back discriminator, and a concurrent
    retry cannot raise.
    """
    assert "ON CONFLICT (org_id, graph_id, event_id) DO NOTHING" in er.INSERT_SQL
    record = _FakeRecord(rowcount=0)
    with _arm(monkeypatch):
        outcome = er.mirror_event(7, "PointAdded", "ev-7", {}, ts="2026-12-01T00:00:00+00:00",
                                  connect=lambda _dsn: record)
    assert outcome.status == er.DUPLICATE
    assert er.deficits() == [], (
        "a duplicate loses nothing — it must not be counted as a hole")
    assert sum(1 for sql, _p in record.statements if sql == er.INSERT_SQL) == 1


def test_a_refused_mirror_row_is_a_named_deficit_and_never_raises(monkeypatch):
    """A record outage is a HOLE, reported; it is not a crashed mutation."""
    record = _FakeRecord(fail_insert=RuntimeError("connection refused"))
    with _arm(monkeypatch):
        outcome = er.mirror_event(8, "PointAdded", "ev-8", {}, ts="2026-12-01T00:00:00+00:00",
                                  connect=lambda _dsn: record)
    assert outcome.status == er.REFUSED and outcome.refusal == "insert"
    assert "connection refused" in (outcome.detail or "")
    state = er.deficits()
    assert len(state) == 1
    assert state[0]["lost"] == 1 and state[0]["stage"] == "insert"
    assert state[0]["types"] == {"PointAdded": 1}
    assert state[0]["first_event_id"] == "ev-8"


def test_a_tenant_scope_refusal_is_not_filed_as_an_insert(monkeypatch):
    """A scope refusal happens BEFORE any statement, so the stage must say so.

    ⛔ THE PROLOGUE SAT INSIDE THE INSERT'S OWN `try` (round-4 review, P3), so a
    connection that BYPASSES RLS — the exact shape `scope_connection` refuses, and it
    refuses before a statement runs — was recorded under stage `insert`. A report
    grouped by stage then read "the INSERT was refused" about an INSERT that was never
    attempted, which is the operator/harm confusion round 9 already fixed one arm over
    for `connect` ("a connect failure is not an insert failure"). The stage names the
    thing that actually failed.
    """
    def _boom(_conn, _org_id):
        raise RuntimeError(
            "this connection BYPASSES RLS — the tenant scope refuses to run on it")

    record = _FakeRecord()
    monkeypatch.setattr("tortoise.record_projection.scope_connection", _boom)
    with _arm(monkeypatch):
        outcome = er.mirror_event(9, "PointAdded", "ev-9", {},
                                  ts="2026-12-01T00:00:00+00:00",
                                  connect=lambda _dsn: record)
    assert outcome.status == er.REFUSED and outcome.refusal == "scope"
    assert er.deficits()[0]["stage"] == "scope"
    assert sum(1 for sql, _p in record.statements if sql == er.INSERT_SQL) == 0, (
        f"no INSERT ran, so the stage cannot be `insert`: {record.statements!r}")
    assert "BYPASSES RLS" in (outcome.detail or ""), (
        "the detail must keep the cause the bucketing no longer carries")
    # ⛔ AND THE HANDLE IS HANDED BACK (round-5 review, P3). This arm is the ONLY
    # disposer on this path, and `_default_connect` returns a POOLED connection whose
    # `close()` puts it back — while a scope refusal is a STANDING deployment state
    # (every append refuses while the role bypasses RLS), so a missing close is one
    # leaked connection per append until the pool is exhausted. Deleting the block kept
    # this whole file green (measured), which is why the two lines are pinned here.
    assert record.rolled_back == 1, (
        "the GUC's transaction is undone before the handle goes back")
    assert record.closed == 1, "a refused handle is handed back, not leaked"


def test_the_deficit_map_is_not_the_feeds_degraded_state(monkeypatch):
    """Two different questions: "the feed is dead" vs "the copy has a hole".

    Conflating them would make every `poll_events` caller refuse to answer over
    a mirror gap, when the graph — the authority — is perfectly healthy.
    """
    record = _FakeRecord(fail_insert=RuntimeError("nope"))
    proj = _proj()
    with _arm(monkeypatch):
        er.mirror_event(9, "PointAdded", "ev-9", {}, ts="2026-12-01T00:00:00+00:00",
                        connect=lambda _dsn: record)
    assert er.deficits(), "the mirror recorded the hole"
    assert event_store.degraded(proj) is None, (
        "the change feed itself is healthy — the GRAPH holds every row")
    er.clear_deficits()
    assert er.deficits() == []


def test_a_later_success_does_not_clear_a_recorded_hole(monkeypatch):
    """The rows in the gap never reached the record.

    A census parked below them would read the record as complete if a success
    could clear the count — the exact reasoning `event_store.record_degraded`
    states for the feed itself, applied to its copy.
    """
    bad = _FakeRecord(fail_insert=RuntimeError("down"))
    good = _FakeRecord()
    with _arm(monkeypatch):
        er.mirror_event(1, "PointAdded", "ev-a", {}, ts="2026-12-01T00:00:00+00:00",
                        connect=lambda _dsn: bad)
        er.mirror_event(2, "PointAdded", "ev-b", {}, ts="2026-12-01T00:00:01+00:00",
                        connect=lambda _dsn: good)
    assert er.deficits()[0]["lost"] == 1, (
        "a later success must not erase the record of the hole")


# ════════════════════════════════════════════════════════════════════════════
# 3. The GRAPH is the authority: the shipped half cannot cost durability
# ════════════════════════════════════════════════════════════════════════════
def test_the_graph_row_lands_and_the_append_succeeds_when_the_mirror_is_broken(monkeypatch):
    """FALSIFIER: an armed, BROKEN mirror must not turn a landed append into a loss.

    The mirror sits on the emit path of a mutation that already committed. If a
    mirror fault could reach `append_event`'s `#9208` handler, the read-back
    would find the graph row and report `False` as a "duplicate" — i.e. a mirror
    bug would be reported as a retry artifact on a row that landed. This pin
    drives the REAL `append_event` with a mirror that raises on EVERY call.

    ⛔ THE FAULT IS INJECTED, not hoped for (review finding 4): the first cut
    defined `explode` and never wired it, so the leg relied on a real connect to
    the fixture's DSN failing — the stated fault class was untested and the pass
    condition was environment-coupled (a reachable DSN would have mirrored the row
    and the assert would have reddened; an unreachable one added a
    `CONNECT_TIMEOUT_SECONDS` wait per iteration to a `core` shard).
    """
    calls: list = []

    def explode(_dsn):
        calls.append(_dsn)
        raise RuntimeError("the record is unreachable")

    monkeypatch.setattr("tortoise.record_writer._default_connect", explode)
    with _arm(monkeypatch):
        for i in range(3):
            proj = _proj()
            assert event_store.append_event(
                proj, i + 1, "PointAdded", {"id": f"p{i}"}, f"ev-{i}",
            ) is True, "the graph write landed, so the append is True"
            assert len(proj.g.creates) == 1
    # ⛔ THE FAULT MUST BE INJECTED, NOT INHERITED FROM THE HOST (review round 2,
    # finding 2). Without this count, deleting the `setattr` above leaves every
    # assertion green: on the sharded pool `_default_connect` raises "no Postgres
    # driver is installed" and on `test-record-postgres` the fixture DSN cannot
    # reach the provisioned server — both produce `insert` refusals and `lost == 3`
    # without one line of this test's fault injection. A leg that passes because the
    # HOST is broken proves nothing about the code.
    assert len(calls) == 3, (
        f"the mirror attempted {len(calls)} connection(s) through the injected "
        "fault — the leg is passing on the host's failure, not on the injection")
    assert len(er.deficits()) == 1 and er.deficits()[0]["lost"] == 3, (
        "every refused mirror row is counted, so the hole is visible")
    # The injected fault raises at CONNECT, so that is the stage the deficit must
    # name (review round 9, P3-4: a connect failure is not an insert failure).
    assert er.deficits()[0]["stage"] == "connect"
    assert event_store.degraded(_proj()) is None, (
        "the FEED is healthy: the graph holds all three rows")


def test_the_armed_CI_job_RUNS_this_file_so_its_live_legs_cannot_skip_green():
    """The ARMED CI JOB runs this file, so its LIVE legs are not skip-green.

    ⛔ THE ARMING IS PINNED, NOT ONLY THE LEGS (review round 2, finding 1).
    `TEST_RECORD_DB_URI` is exported by exactly one job, `test-record-postgres`,
    and that job runs an EXPLICIT file list — so a file it does not name skips its
    live legs on every lane that does run it and the job's own zero-skip gate
    cannot see them (`record-postgres-leg-gate.py` reads the junit XML of what
    RAN). Deleting one line of `python-ci.yml` therefore restores the
    permanently-unexecuted gate with `core:`/`durations:` registrations, the
    manifest pins and every other live leg still green. The wiring is read out of
    the workflow itself, the precedent `tests/test_13337_cache_graph_declaration.py`
    set for the same class.
    """
    import yaml

    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "python-ci.yml")
                        .read_text(encoding="utf-8"))
    steps = wf["jobs"]["test-record-postgres"]["steps"]
    assert any("tests/test_13094_graphevent_record_home.py" in str(s.get("run", ""))
               for s in steps), (
        "no step of test-record-postgres RUNS this file — its four LIVE legs are "
        "back to skipping everywhere with nothing to notice it")
    assert any(str(s.get("uses", "")).endswith("postgres-provision") for s in steps), (
        "this job provisions no record database, so the live legs cannot arm")


def test_a_mirror_failure_BEFORE_mirror_event_still_records_a_deficit(monkeypatch):
    """P3-3: the outer handler's failure class is a NAMED deficit, not just a log.

    `_mirror_append` catches what arrives BEFORE `mirror_event`'s own try — the
    lazy import, `mirror_armed()`, `_tenant()`'s `record_writer` import — and those
    used to be logged and recorded nowhere, which is the half of "never silent" the
    module docstring promises. Because the record is then wholly empty, `compare()`
    answers `no_verdict` ("a tenant/arming question") rather than `short`, so the
    hole had no reader at all.
    """
    from tortoise import event_record as _er

    def boom(*_a, **_k):
        raise RuntimeError("the event_record module could not even import")

    monkeypatch.setattr(_er, "mirror_armed", boom)
    proj = _proj()
    assert event_store.append_event(proj, 1, "PointAdded", {}, "ev-outer") is True
    assert len(proj.g.creates) == 1, "the graph write is the authority and it landed"
    recorded = _er.deficits()
    assert len(recorded) == 1, "the outer handler recorded nothing — a silent hole"
    assert recorded[0]["stage"] == "mirror-unavailable"
    assert recorded[0]["lost"] == 1
    event_store.clear_degraded()


def test_the_mirror_runs_only_after_the_graph_write(monkeypatch):
    """ORDER IS THE CONTRACT. A mirror that ran first could file a row the graph
    then failed to hold — a record row with no authority behind it."""
    order: list[str] = []
    record = _FakeRecord()

    class _OrderedGraph(_FakeGraph):
        def query(self, cypher, params=None, timeout=None):
            if cypher.lstrip().startswith("CREATE (e:GraphEvent"):
                order.append("graph")
            if "RETURN count(e)" in cypher:
                return _Rows([[0]])
            return _Rows([])

    proj = _proj()
    proj.g = _OrderedGraph()
    original = record.cursor

    def cursor():
        order.append("record")
        return original()

    record.cursor = cursor  # type: ignore[method-assign]
    monkeypatch.setattr("tortoise.record_writer._default_connect",
                        lambda dsn: record)
    with _arm(monkeypatch):
        assert event_store.append_event(
            proj, 1, "PointAdded", {}, "ev-order",
            mirror_tenant=("org-13094", "graph-13094"),
        ) is True
    assert order[0] == "graph", order
    assert set(order[1:]) == {"record"}, (
        "every record statement must follow the graph write (the mirror's own "
        "tenant-scope prologue opens a cursor too, so the count is not the "
        "assertion)")
    assert order.count("graph") == 1, order


def test_a_failed_graph_write_still_mirrors_nothing(monkeypatch):
    """The other half of the order: no graph row, no record row."""
    called = []
    record = _FakeRecord()

    class _FailingGraph(_FakeGraph):
        def query(self, cypher, params=None, timeout=None):
            if cypher.lstrip().startswith("CREATE (e:GraphEvent"):
                raise RuntimeError("store refused the write")
            if "RETURN count(e)" in cypher:
                return _Rows([[0]])
            return _Rows([])

    proj = _proj()
    proj.g = _FailingGraph()
    monkeypatch.setattr("tortoise.record_writer._default_connect",
                        lambda dsn: (called.append(dsn), record)[1])
    with _arm(monkeypatch):
        try:
            assert event_store.append_event(proj, 1, "PointAdded", {}, "ev-fail") is False
        finally:
            # A REFUSED graph write is a real degraded feed (#9208) — the state
            # is process-global, so this test clears it the way every test in
            # `test_9208_change_feed_degraded.py` must.
            event_store.clear_degraded()
    assert called == [], "a refused graph write must not reach the mirror"
    assert record.statements == []


# ════════════════════════════════════════════════════════════════════════════
# 4. The census — the measurement that gates any cutover
# ════════════════════════════════════════════════════════════════════════════
def _row(seq: int, eid: str, type_: str = "PointAdded") -> dict:
    return {"seq": seq, "event_id": eid, "type": type_, "ts": "2026-12-01T00:00:00Z",
            "payload": {"n": seq}}


def test_a_by_value_tenant_reaches_the_mirror_through_the_emit_door(monkeypatch):
    """Finding 1's pin: the CARRIED tenant travels with the append.

    The hosted REST lane binds its tenant BY VALUE and enters no ambient scope by
    design, so an ambient-only resolution answers `no_tenant` there — the mirror
    would refuse 100% of appends on the one lane built for multi-tenancy, the
    record would stay empty, and `compare()` reports an empty record as
    `no_verdict` (not `short`), so the coverage gate could never catch it. That is
    `#10067` one level over, and the fix is the same: pass the carried tenant.

    ⛔ This drives the REAL `sdk._emit_event` and captures what it hands
    `append_event`, because asserting the source text would pass for a call site
    that never executes. The stub supplies the three handles the door touches
    before and after the append; the append itself is replaced.
    """
    from unittest.mock import patch

    from tortoise.sdk import TortoiseSDK

    captured: dict = {}

    def fake_append(proj, seq, type_, payload, event_id, **kwargs):
        # ⛔ ITEM ASSIGNMENT, not `captured |= kwargs`: an augmented assignment in a
        # nested function rebinds `captured` into the LOCAL scope (`UnboundLocalError`
        # at call time), and `.update(` is an untyped receiver the privatisation
        # ratchet counts. Both are traps; this is neither.
        for key, value in kwargs.items():
            captured[key] = value
        return True

    class _Stub:
        _record_tenant = ("org-carried", "graph-carried")

        def _get_proj(self):
            return object()

        def _ulid(self):
            return "ev-carried"

        def _get_event_log(self):
            return None

        def _record_write_without_journal(self, *a, **k):
            return None

    emit = TortoiseSDK._emit_event.__get__(_Stub(), _Stub)
    with patch.object(event_store, "append_event", fake_append), \
            patch.object(event_store, "ensure_event_schema", lambda _p: None), \
            patch.object(event_store, "next_seq", lambda _p: 1):
        emit("PointAdded", {"id": "p1"}, point={"id": "p1"})
    assert captured.get("mirror_tenant") == ("org-carried", "graph-carried"), (
        f"the emit door passed {captured!r} — without the CARRIED tenant the "
        "mirror refuses every append on the by-value lane (#10067's shape)")


def test_the_page_bound_is_the_feeds_own_number_not_a_second_literal():
    """P3-1: the record door's page bound IS the graph door's, by construction.

    Two literals would let the two doors disagree about what a full page is, which
    is how a short page gets read as "drained" (#8447) — and nothing pinned them
    together, so the drift would have been latent until a cutover lane paged both.

    ⛔ IDENTITY, NOT EQUALITY (round-26 review, P3). The first cut asserted
    `er.MAX_PAGE is event_store.MAX_PAGE or er.MAX_PAGE == event_store.MAX_PAGE`, whose
    second arm makes the whole expression `==`: a re-typed `MAX_PAGE = 1000` in this
    module passed it (`False True`, measured), which is exactly the second source of
    truth the docstring says is pinned out. An `int` from another module is not the same
    object, so `is` is the arm that observes a literal.
    """
    assert er.MAX_PAGE is event_store.MAX_PAGE, (
        "the record door re-typed the feed's page bound instead of importing it — "
        f"two objects where the graph door owns exactly one: {er.MAX_PAGE!r}")
    assert er.MAX_PAGE == 1000, "the feed's declared bound moved — re-derive this pin"


def test_the_two_doors_agree_on_which_page_sizes_they_accept():
    """P3-2: `record_rows`' domain is `read_after`'s, not a narrower one.

    The first cut demanded `isinstance(limit, int)`, so `10.0` and `np.int64(10)`
    were accepted by the graph door and refused here — a trap for the step-3
    cutover lane paging BOTH doors with one value. The rule is now `read_after`'s
    verbatim: `int(raw)` must round-trip, and `bool` is refused explicitly.
    """
    import decimal

    class _Conn:
        """Enough of a connection for the refusal path only."""

    class _Graph:
        """Enough of a graph for `read_after`'s domain check only.

        ⛔ `g` IS WHAT MAKES THIS DOUBLE REACH THE QUERY (round 14, P3-1).
        `read_after` reaches the graph as `proj.g.query(...)`
        (`event_store.py:1065`), so a double with no `g` raised `AttributeError`
        BEFORE `query` — the guard then could not fire under any mutation and
        merely misstated its own mechanism. With `self.g = self` the door really
        does ask, and `queried` records whether it got that far.
        """

        def __init__(self):
            self.g = self
            self.queried = False

        def query(self, cypher, params=None, timeout=None):
            self.queried = True
            raise AssertionError("the domain check must refuse before any query")

    accepted = (10, 10.0, decimal.Decimal("10"))
    refused = (True, False, 0, -1, MAX_PAGE_BEYOND, 2.9, "10", float("inf"),
               float("nan"), None)
    # ⛔ BOTH DOORS ARE DRIVEN (round 13, P3): a pin whose name claims a two-sided
    # agreement and calls one side is the "claimed coverage that did not exist"
    # class. And each leg now asserts BOTH halves of the domain check's promise:
    # an ACCEPTED value must reach the graph (proving it got past the check), and a
    # REFUSED one must NOT (proving the refusal happens before any query). `queried`
    # is what makes the graph door's own guard observable rather than dead weight
    # (round 14, P3-1).
    for value in accepted:
        graph = _Graph()
        # `g=graph` binds the loop variable per iteration (ruff B023) rather than
        # leaving the closure to read whatever `graph` holds when it runs.
        for door in (lambda v: er.record_rows(_Conn(), org_id="o", graph_id="g", limit=v),
                     lambda v, g=graph: event_store.read_after(g, 0, limit=v)):
            try:
                door(value)
            except ValueError as exc:  # pragma: no cover - the assertion below
                raise AssertionError(
                    f"a door refused {value!r}, which the other accepts: {exc}") from None
            except Exception:
                pass  # past the domain check: this leg's subject
        assert graph.queried, (
            f"the graph door never asked the graph for {value!r} — either the domain "
            "check refused a value the record door accepts, or the double cannot be "
            "reached as `proj.g` and this pin proves nothing")
    for value in refused:
        graph = _Graph()
        for door in (lambda v: er.record_rows(_Conn(), org_id="o", graph_id="g", limit=v),
                     lambda v, g=graph: event_store.read_after(g, 0, limit=v)):
            try:
                door(value)
            except ValueError:
                continue
            except Exception as exc:  # pragma: no cover
                raise AssertionError(
                    f"a door accepted {value!r} and failed later with "
                    f"{type(exc).__name__}: {exc}") from exc
            raise AssertionError(f"a door ACCEPTED {value!r}")
        assert not graph.queried, (
            f"a door asked the graph for a page of {value!r}: the refusal must come "
            "BEFORE any query")


MAX_PAGE_BEYOND = er.MAX_PAGE + 1


def test_the_default_page_size_is_the_door_it_mirrors_default():
    """P3-2: an un-argumented `record_rows` must mean `read_after`'s page.

    Two doors whose defaults differ by an order of magnitude make an
    un-argumented call mean two different pages — the same class as two different
    `MAX_PAGE`s, one level down. Read off `read_after`'s own signature rather than
    restated, so a change there reds here.
    """
    import inspect

    read_after_default = inspect.signature(
        event_store.read_after).parameters["limit"].default
    assert read_after_default == er.DEFAULT_PAGE
    assert er.DEFAULT_PAGE < er.MAX_PAGE, (
        "the default page IS the door's default, never its maximum")
    sig = inspect.signature(er.record_rows)
    assert sig.parameters["limit"].default == er.DEFAULT_PAGE


def test_a_caller_supplied_column_list_cannot_reach_the_statement():
    """P3 (round 14, finding 4): an identifier is not a bind parameter.

    `record_rows` joins `columns` into the `SELECT`, and Postgres binds VALUES, not
    names — so every other caller-influenced value on that statement (`after_seq`,
    `types`, `limit`) is a parameter while this one is INTERPOLATED by
    construction. Nothing passes a custom list today, which is why this is latent
    rather than exploitable; it is pinned now because step 3/4's reader is the first
    caller that would pass a reader-derived list, and the module already holds the
    allowlist (`MIRRORED_COLUMNS`) the check needs.

    The refusal must come BEFORE any statement: a filter applied after the SQL is
    built is the failure mode, not the fix.
    """
    conn = _FakeRecord(rows=[(7, "ev-7")])
    assert er.record_rows(conn, org_id="o", graph_id="g",
                          columns=("seq", "event_id")) == [
        {"seq": 7, "event_id": "ev-7"}], (
        "a SUBSET of the mirrored columns is the supported ask, not a refusal")
    assert any(sql.startswith("SELECT seq, event_id FROM public.graph_event")
               for sql, _params in conn.statements), (
        f"the subset was not the statement's select list: {conn.statements!r}")

    # ⛔ AN EMPTY SUBSET IS THE FOURTH BAD INPUT (round-32 review, P3): it passes the
    # allowlist vacuously and renders `SELECT  FROM …`, i.e. a 42601 from the driver
    # instead of the refusal every other bad input gets.
    empty = _FakeRecord()
    with pytest.raises(ValueError, match="at least one"):
        er.record_rows(empty, org_id="o", graph_id="g", columns=())
    assert empty.statements == [], (
        f"an empty column list reached a statement: {empty.statements!r}")

    for bad in (("seq", "event_id FROM public.graph_event; DROP TABLE points--"),
                ("*",), ("seq", "secret")):
        untouched = _FakeRecord()
        with pytest.raises(ValueError, match="subset of"):
            er.record_rows(untouched, org_id="o", graph_id="g", columns=bad)
        assert untouched.statements == [], (
            f"{bad!r} reached a statement — the allowlist must refuse before any "
            "SQL is built, not filter after it")


def test_the_record_door_hands_back_the_feeds_ts_shape_not_a_datetime():
    """The two doors must agree on every field's TYPE, `ts` included.

    `record_rows`'s contract is `read_after`'s shape "field for field", because the
    cutover (steps 3–5) swaps one door for the other. The record's `ts` column is a
    `timestamptz` on purpose (the migration header's retention argument), so a
    cursor hands back a `datetime` while `read_after` hands back the ISO-8601
    string the node stores — a type divergence `compare()` cannot see, because the
    census pairs `event_id`/`seq`/type and never `ts`, so it would certify
    `covered` across it and the next lane's `ts` consumers (string slicing,
    `json.dumps`) would break at the flip. Dropping the serialization in
    `_feed_iso` reddens this row.
    """
    from datetime import datetime, timedelta, timezone

    fed = datetime(2026, 12, 1, 0, 0, 0, 123456, tzinfo=UTC)
    conn = _FakeRecord(rows=[(7, fed, "PointAdded", "ev-7", {"n": 7})])
    rows = er.record_rows(conn, org_id="o", graph_id="g")
    # ⛔ THE LITERAL, not `fed.isoformat()` (round 16's P3-1; wording corrected by
    # round 17, which measured the original justification FALSE). The production
    # writer is `_iso_now`, which is UTC, so byte-identity with `read_after` means
    # THIS string — and an expectation computed from the row's own input re-derives
    # it instead of pinning it. The sibling assert this replaced re-tested that same
    # derived string, so no PRODUCTION mutant could make it the failing line
    # (agent-infra#3442 rule 3); it did catch a TEST-SIDE input change, and that
    # coverage is not dropped — the literal folded into the row above pins input and
    # output at once (bumping `fed`'s microseconds reds this row).
    assert rows == [{"seq": 7, "ts": "2026-12-01T00:00:00.123456+00:00",
                     "type": "PointAdded", "event_id": "ev-7", "payload": {"n": 7}}], (
        "the record door handed back a datetime, or a spelling the feed does not "
        f"use, where the graph door hands back the feed's ISO-8601 string: {rows!r}")
    # An instant that arrived with another offset is spelled the population's way
    # (`+00:00`) — the instant is the contract, the caller's spelling is not.
    plus2 = datetime(2026, 12, 1, 2, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    shifted = er.record_rows(_FakeRecord(rows=[(1, plus2, "PointAdded", "ev-1", {})]),
                             org_id="o", graph_id="g")
    assert shifted[0]["ts"] == "2026-12-01T00:00:00+00:00", (
        f"a non-UTC instant was not normalized to the feed's UTC spelling: "
        f"{shifted[0]['ts']!r}")
    # Passed through, never coerced: a `columns` ask that omits `ts` yields no `ts`
    # key at all, and a string already in the wire shape is left alone.
    narrowed = er.record_rows(_FakeRecord(rows=[("ev-7",)]),
                              org_id="o", graph_id="g", columns=("event_id",))
    assert narrowed == [{"event_id": "ev-7"}]
    assert er._feed_iso("2026-12-01T00:00:00+00:00") == "2026-12-01T00:00:00+00:00"


def test_the_read_door_leaves_the_callers_transaction_open():
    """The read door's transaction boundary is the CALLER's (review, P1).

    `record_rows`/`record_span` used to end their caller's transaction with a bare
    `conn.rollback()` — "release the transaction the GUC lives in" — from a READ
    helper nothing looks at for transaction control, so any write the caller had
    already made on that connection was silently discarded. The record already
    pays for the correct shape elsewhere (`record_projection._EXPORT_READ_SAVEPOINT`,
    and `postgres_bytes`' `#12781` measurement: without the savepoint the caller's
    `commit()` became a ROLLBACK and the write was gone).

    Two directions, both pinned: NO `conn.rollback()` is ever issued, and the scope
    is taken inside a savepoint that is rolled back TO and RELEASED — which is what
    also un-sets the transaction-local tenant GUC instead of leaving the caller's
    remaining statements scoped to this read's tenant.
    """
    conn = _FakeRecord(rows=[(7, "2026-12-01T00:00:00+00:00", "PointAdded",
                              "ev-7", {"n": 7})])
    assert er.record_rows(conn, org_id="o", graph_id="g")[0]["event_id"] == "ev-7"
    assert conn.rolled_back == 0, (
        "the read door rolled the CALLER's transaction back — every write the "
        f"caller had made on it is gone: {conn.statements!r}")
    sqls = [sql for sql, _params in conn.statements]
    assert sqls[0].startswith("SAVEPOINT "), (
        f"the scope must open inside a savepoint, before any SET: {sqls!r}")
    assert any(s.startswith("ROLLBACK TO SAVEPOINT ") for s in sqls), (
        f"the read never rolled back TO its savepoint, so the tenant GUC stays "
        f"set on the caller's transaction: {sqls!r}")
    assert any(s.startswith("RELEASE SAVEPOINT ") for s in sqls), (
        f"the savepoint was left open on the caller's handle: {sqls!r}")
    # ⛔ PRESENCE IS NOT ORDER (review round 23, P3-1), AND NEITHER IS ORDER ALONE
    # (round 24, P3). Rolling the savepoint back BEFORE the read would undo the tenant
    # GUC first, so the SELECT runs with an empty GUC and the RLS policy denies every
    # row — a silent zero-row read. The same silent shape arrives from the other side:
    # applying the `set_config` AFTER the read keeps `SAVEPOINT < SELECT < ROLLBACK`
    # intact and still reads unscoped, which is why the SCOPE POSITION is pinned here
    # too, not just the savepoint's.
    opened = next(i for i, s in enumerate(sqls) if s.startswith("SAVEPOINT "))
    read = next(i for i, s in enumerate(sqls)
                if s.startswith("SELECT ") and "public.graph_event" in s)
    closed = next(i for i, s in enumerate(sqls)
                  if s.startswith("ROLLBACK TO SAVEPOINT "))
    assert opened < read < closed, (
        "the read must be issued INSIDE the savepoint, before it is rolled back: "
        f"{sqls!r}")
    scoped = next(i for i, s in enumerate(sqls)
                  if "set_config('app.current_org_id'" in s)
    assert scoped < read, (
        "the tenant scope must be applied BEFORE the read, or the RLS policy denies "
        f"every row and the door returns a silent zero: {sqls!r}")


def test_the_span_door_takes_the_same_savepoint_as_the_page_door():
    """The P1 fix covers BOTH read doors, and only one of them was pinned (P2).

    `record_span` is the aggregate half of the census and it carried the SAME bare
    `conn.rollback()`; a dispatcher that rolled the caller's transaction back is
    not less destructive because it returned a count instead of rows. The page
    door's rows were pinned by the leg above and the span door's were not, so
    reverting `record_span` alone left the whole suite green.
    """
    conn = _FakeRecord(span=(2, 5, 3), rows=[("PointAdded", 2)])
    span = er.record_span(conn, org_id="o", graph_id="g")
    assert span == {"count": 2, "max_seq": 5, "min_seq": 3,
                    "by_type": {"PointAdded": 2}}, span
    assert conn.rolled_back == 0, (
        "the SPAN door rolled the CALLER's transaction back — every write the "
        f"caller had made on it is gone: {conn.statements!r}")
    sqls = [sql for sql, _params in conn.statements]
    assert sqls[0].startswith("SAVEPOINT "), (
        f"the span's scope must open inside a savepoint, before any SET: {sqls!r}")
    assert any(s.startswith("ROLLBACK TO SAVEPOINT ") for s in sqls), (
        f"the span door never rolled back TO its savepoint: {sqls!r}")
    assert any(s.startswith("RELEASE SAVEPOINT ") for s in sqls), (
        f"the span door left its savepoint open on the caller's handle: {sqls!r}")


def test_a_failed_savepoint_cleanup_is_warned_on_both_arms(monkeypatch, caplog):
    """The recovery's OWN failure is the safety property, so it must be audible (P2).

    Two arms, and neither may look like the harmless path:
    - after a read that SUCCEEDED, a cleanup that cannot be issued leaves the
      caller's transaction dirty, so the rows are thrown away with a raise rather
      than returned (`25P02` next statement, `commit()` becomes a ROLLBACK);
    - after a read that FAILED, the ORIGINAL error is what propagates (the caller
      acts on the read) and the cleanup's own failure is WARNED, not raised over
      it.
    Without these legs, deleting the WARNING and the `raise` returned rows under a
    possibly-ABORTED transaction and the suite stayed green.
    """
    import logging

    # The READ's failure is a DIFFERENT exception type from the CLEANUP's, so a leg
    # that propagated the cleanup's error cannot pass by matching the wrong arm.
    import tortoise.record_projection as rp

    logged = "tortoise.event_record"
    # ── success arm: the read works, the cleanup does not
    conn = _FakeRecord(rows=[(7, "2026-12-01T00:00:00+00:00", "PointAdded",
                              "ev-7", {"n": 7})], fail_cleanup=True)
    with caplog.at_level(logging.WARNING, logger=logged), \
            pytest.raises(RuntimeError, match="savepoint cleanup"):
        er.record_rows(conn, org_id="o", graph_id="g")
    warned = [r for r in caplog.records
              if r.levelno == logging.WARNING and "savepoint" in r.getMessage()]
    assert warned, (
        "a cleanup that failed after a SUCCESSFUL read returned nothing to the "
        f"caller and said nothing either: {[r.getMessage() for r in caplog.records]}")
    assert "may now be ABORTED (25P02)" in warned[0].getMessage(), (
        "the WARNING must name what it costs the caller: "
        f"{warned[0].getMessage()!r}")
    assert conn.rolled_back == 0, (
        f"the cleanup fell back to the caller's transaction: {conn.statements!r}")

    # ── failure arm: the read fails AND the cleanup fails — the READ's error wins
    caplog.clear()
    conn2 = _FakeRecord(rows=[], fail_cleanup=True)

    def _boom(_conn, _org_id):
        raise ValueError("the tenant scope could not be applied")

    with monkeypatch.context() as patch:
        patch.setattr(rp, "scope_connection", _boom)
        with caplog.at_level(logging.WARNING, logger=logged), \
                pytest.raises(ValueError, match="tenant scope"):
            er.record_rows(conn2, org_id="o", graph_id="g")
    assert [r for r in caplog.records
            if r.levelno == logging.WARNING and "savepoint" in r.getMessage()], (
        "the cleanup failed after a failed read and said nothing — the caller's "
        "transaction may now be ABORTED and nothing names it")
    assert conn2.rolled_back == 0


def test_a_failed_read_recovers_to_its_own_savepoint(monkeypatch):
    """A read that fails must not leave the caller's transaction ABORTED (P1).

    In PostgreSQL a failed statement poisons the enclosing transaction (`25P02`)
    until a ROLLBACK, so the recovery is the safety property: it must `ROLLBACK TO`
    the read's own savepoint (not the caller's whole transaction) and still let the
    original failure propagate, because that is what the caller acts on.
    """
    conn = _FakeRecord(rows=[])

    def _boom(_conn, _org_id):
        raise RuntimeError("the tenant scope could not be applied")

    monkeypatch.setattr("tortoise.record_projection.scope_connection", _boom)
    with pytest.raises(RuntimeError, match="tenant scope"):
        er.record_rows(conn, org_id="o", graph_id="g")
    assert conn.rolled_back == 0, (
        f"a FAILED read ended the caller's transaction: {conn.statements!r}")
    sqls = [sql for sql, _params in conn.statements]
    assert any(s.startswith("ROLLBACK TO SAVEPOINT ") for s in sqls), (
        f"the caller's transaction is left ABORTED (25P02): {sqls!r}")
    assert any(s.startswith("RELEASE SAVEPOINT ") for s in sqls), (
        f"the failed read leaked its savepoint: {sqls!r}")


def test_an_autocommit_connection_is_refused_by_name():
    """`25P01` by driver error is not a diagnosis; a refusal is (P3).

    `set_config(..., true)` is transaction-local, so on an autocommit connection the
    policy reads an empty GUC and denies every row — and `SAVEPOINT` outside a
    transaction block raises `25P01` anyway. The door refuses BEFORE any statement,
    so an injected handle gets a sentence naming the fix instead of a driver error.
    """
    conn = _FakeRecord(rows=[])
    conn.autocommit = True
    with pytest.raises(RuntimeError, match="INSIDE a transaction"):
        er.record_rows(conn, org_id="o", graph_id="g")
    assert conn.statements == [], (
        f"an autocommit connection reached a statement: {conn.statements!r}")
    with pytest.raises(RuntimeError, match="INSIDE a transaction"):
        er.record_span(conn, org_id="o", graph_id="g")
    assert conn.statements == [], conn.statements


def test_a_connect_failure_is_named_apart_from_an_insert_failure(monkeypatch):
    """P3-4: "the record is unreachable" and "the statement was refused" differ.

    They were recorded under one stage, so the deficit map — the only place either
    is visible — could not tell an operator which one to fix.
    """
    def unreachable(_dsn):
        raise RuntimeError("connection refused")

    with _arm(monkeypatch):
        outcome = er.mirror_event(1, "PointAdded", "ev-connect", {},
                                  ts="2026-12-01T00:00:00+00:00", connect=unreachable)
    assert outcome.status == er.REFUSED and outcome.refusal == "connect"
    assert er.deficits()[0]["stage"] == "connect"
    er.clear_deficits()
    record = _FakeRecord(fail_insert=RuntimeError("policy"))
    with _arm(monkeypatch):
        outcome = er.mirror_event(1, "PointAdded", "ev-insert", {},
                                  ts="2026-12-01T00:00:00+00:00",
                                  connect=lambda _dsn: record)
    assert outcome.refusal == "insert"
    assert er.deficits()[0]["stage"] == "insert", (
        "a refused statement must not be filed under the connect stage")


def test_a_fully_mirrored_population_is_covered():
    rows = [_row(1, "a"), _row(2, "b"), _row(3, "c")]
    verdict = er.compare(rows, [dict(r) for r in rows])
    assert verdict["verdict"] == er.COVERED, verdict
    assert verdict["graph_max_seq"] == 3 and verdict["record_max_seq"] == 3


def test_a_record_that_is_one_row_behind_is_short_and_both_counts_are_named():
    """FALSIFIER (a) of the route: a short record REFUSES, and says by how much."""
    graph = [_row(1, "a"), _row(2, "b"), _row(3, "c")]
    record = [_row(1, "a"), _row(2, "b")]
    verdict = er.compare(graph, record)
    assert verdict["verdict"] == er.SHORT
    assert verdict["graph_rows"] == 3 and verdict["record_rows"] == 2
    assert "record 2 row(s) against the graph's 3" in verdict["reason"]
    assert verdict["record_max_seq"] == 2 and verdict["graph_max_seq"] == 3


def test_a_record_holding_every_row_at_the_wrong_coordinate_is_short():
    """The silent-subscriber-gap shape: the rows are there, the CURSOR is not.

    A subscriber names the seq it has seen. If the record's coordinate disagrees
    the same events are re-delivered or skipped, so `covered` must not be
    reachable by count alone.
    """
    graph = [_row(5, "a"), _row(6, "b")]
    record = [_row(3, "a"), _row(4, "b")]
    verdict = er.compare(graph, record)
    assert verdict["verdict"] == er.SHORT
    assert verdict["graph_max_seq"] == 6 and verdict["record_max_seq"] == 4


def test_a_missing_event_type_is_named_as_a_deficit():
    graph = [_row(1, "a", "PointAdded"), _row(2, "b", "PointRetracted")]
    record = [_row(1, "a", "PointAdded")]
    verdict = er.compare(graph, record)
    assert verdict["verdict"] == er.SHORT
    assert verdict["missing_types"] == ["PointRetracted"]


def test_a_mapped_type_is_not_coverage_it_is_a_named_gap():
    """`PointRetracted` vs `EntityMutated` — "we cannot compare it" is not covered."""
    graph = [_row(1, "a", "PointRetracted")]
    record = [_row(1, "a", "EntityMutated")]
    verdict = er.compare(graph, record)
    assert verdict["verdict"] == er.SHORT
    assert verdict["missing_types"] == ["PointRetracted"]


def test_a_re_paired_population_is_short_even_though_every_count_agrees():
    """FALSIFIER: a PERMUTED population must not certify `covered` (round 13, P2).

    Graph `a@1 b@2 c@3`, record `a@3 b@2 c@1`: the counts agree, the `event_id`
    sets agree, the per-type counts agree and `max(seq)` agrees — so every check
    this census had before this arm returned `covered` over exactly the silent
    subscriber gap it exists to refuse (a subscriber parked at 2 is served
    `{a, c}` by the record and `{b, c}` by the graph). A permutation cannot come
    from the mirror, which copies the authority's own `seq`; it comes from a
    BACKFILL that re-derives `seq` from journal order, which is what step 3 adds.
    """
    graph = [_row(1, "a"), _row(2, "b"), _row(3, "c")]
    record = [_row(3, "a"), _row(2, "b"), _row(1, "c")]
    verdict = er.compare(graph, record)
    assert verdict["verdict"] == er.SHORT, (
        "a permuted population certified coverage: every event moved, and the "
        "population maximum is the only thing the old checks could see")
    assert verdict["reordered_event_ids"] == 2, verdict
    assert "DIFFERENT seq" in verdict["reason"]
    # …and the per-row pairing is not a blanket refusal: the same rows in the same
    # coordinates stay covered.
    assert er.compare(graph, [dict(row) for row in graph])["verdict"] == er.COVERED


def test_an_extra_record_row_is_short_too():
    """A record row the graph does not hold is a row with no authority behind it."""
    graph = [_row(1, "a")]
    record = [_row(1, "a"), _row(2, "b")]
    verdict = er.compare(graph, record)
    assert verdict["verdict"] == er.SHORT
    assert verdict["extra_event_ids"] == 1


def test_a_record_only_row_publishes_the_retention_reading_and_a_gap_does_not():
    """`short` is unchanged — but a PURGE must not read as "backfill me" (P2).

    The graph purges (`event_store`'s `DETACH DELETE`) while the record is
    append-only (the migration: "SELECT+INSERT and NO update/delete"), so a
    retention-purged tenant legitimately holds rows the graph no longer has. The
    verdict stays `SHORT` — the populations DO disagree and this census does not get
    to guess why — but the report has to name both readings, because backfilling a
    purge writes the longer-lived copy's own rows a second time. The annotation is
    withheld the moment there is a real COVERAGE deficit, so it can never become a
    blanket excuse for a missing row.
    """
    purged = er.compare([_row(1, "a")], [_row(1, "a"), _row(2, "b")])
    assert purged["verdict"] == er.SHORT, purged
    assert purged["extra_event_ids"] == 1, purged
    reading = purged.get("record_only_reading")
    assert reading, f"a record-only row published no retention reading: {purged}"
    assert "RETENTION" in reading and "graph_min_seq" in reading, reading
    # ⚠️ THIS LEG PINS PRESENCE, NOT PROVENANCE (round-8 review, F1). It reads as if
    # it proved the number is the GRAPH's minimum, but the graph's minimum and the
    # record's are BOTH `1` on this population (`graph [a@1]` vs `record [a@1, b@2]`),
    # so an implementation that used the RECORD's minimum satisfies it unchanged —
    # the exact inversion `record_span`'s minimum produces. The provenance is pinned
    # where the two minima DIFFER: the `purged_prefix` leg below (graph `5,6` vs
    # record `1,5,6` — min 1, max 6, NOT a contiguous range — asserting the field AND
    # the rendered `(5)`). Naming one
    # instrument here instead would re-introduce the absolute the round-5 cut removed,
    # since `purge_expired` can leave an absence above that number.
    assert purged["graph_min_seq"] == 1, purged
    # ⛔ `purge_expired` deletes on `ts`, not `seq`, and a caller-supplied `ts` need
    # not agree with `seq` order — so the reading must NOT promise that a purge
    # leaves a contiguous prefix. Lowercased, so a re-introduction in any casing
    # reds it (round-2 review, P3: the earlier assertion pinned the ALL-CAPS spelling
    # only, which no candidate wording uses).
    assert "prefix" not in reading.lower(), reading
    # ⛔ …and it must NOT send the operator to `record_span`'s `min_seq`, which is the
    # RECORD's oldest row: every extra row is IN the record, so "absent seqs below
    # it" is false in exactly the purge case it would be asked about (round-2
    # review, P2). ⛔ `run \`record_span\`` alone pinned ONE PHRASING (round-28 review,
    # P2): the paragraph could be re-cut to INSTRUCT that comparison — “compare
    # against `record_span`'s `min_seq` … it is the right number” — and stay green. The
    # prohibition is pinned as a prohibition now.
    # ⛔ A PHRASE-PIN CANNOT PROTECT A PARAGRAPH, SO THE PARAGRAPH IS FROZEN (round-24 →
    # round-30 review). Five consecutive rounds closed ONE spelling each — the path
    # names, then the bare conclusions, then the subject binding, then the predicate,
    # then the prohibition's phrasing — and the next mutant was always outside the
    # spelling just added. Round 30's reached the SAME harm through the module's other
    # record-side instrument: `"`record_rows` hands the record back oldest-first:
    # compare your absences against its first `seq` — it is the right number"` kept
    # every substring above and the cardinality arm (measured green).
    # This is OPERATOR-FACING GUIDANCE whose entire value is that it cannot rot
    # silently, and the assertion below already says a re-cut must re-pin — so the pin
    # is the reading VERBATIM. Every future re-cut reds here by construction; that is
    # the point, and updating the hash is the deliberate act of re-reading the guidance.
    # ⛔ THE TEMPLATE IS WHAT IS FROZEN, AND IT IS THE ONLY RENDERING PATH (round-32
    # review, P1). A hash of one RENDERED string pinned a population, not the
    # guidance: the reviewer emitted round-30's harmful `record_span` instruction under
    # `if len(extra) > 3` and under `if graph_min > 1`, and BOTH read green — every leg
    # held one or three extras above `graph_max`, so a branch that only fires elsewhere
    # was untouched. `compare()` now formats a module constant, so a conditional
    # rendering cannot exist without changing this hash; the equality below proves the
    # call site really uses it (with the two placeholders it declares, and no others).
    assert hashlib.sha256(er.RECORD_ONLY_READING.encode()).hexdigest() == (
        "f4227d93fc6c0cd658d4d7b2e09be51615cc3e893ae679200bcf4fb387f6fac6"), (
        "the retention reading's TEMPLATE changed — re-read it as operator-facing "
        "guidance, then re-pin this hash deliberately: "
        f"{er.RECORD_ONLY_READING!r}")
    assert reading == er.RECORD_ONLY_READING.format(count=1, graph_min=1), (
        "the reading is not this template rendered with (count, graph_min) — a second "
        f"rendering path exists: {reading}")
    # ⛔ ONE RENDERING IS NOT THE READING (round-31 review, P1). The paragraph is an
    # f-string over `len(extra)` and `graph_min`, so the hash above pins only the
    # 1-extra case — and BOTH legs in this file publish exactly one extra row, so a
    # multi-row purge rendered freely: the reviewer's branch emitted round-30's harmful
    # `record_rows` instruction for `len(extra) > 1` and every pin above read green.
    # The COUNT is the only thing a different population may change, so the other
    # rendering is bound to the frozen text by construction.
    # ⛔ A TEMPLATE HASH PINS THE TEXT, NOT THE CALL SITE (round-32 review, P1 twice): a
    # conditional `+ " run \`record_span\` …" if len(extra) > 3 else ""` left the template
    # byte-identical and every leg above green (measured — no leg here holds four
    # extras). Populations cannot enumerate the branches, so the CALL SITE is pinned
    # instead: the only value ever assigned to `record_only_reading` is this template
    # formatted with exactly (count, graph_min) — no concatenation, no branch, no
    # second renderer.
    # ⛔ AND ONE WRITER IS NOT THE ONLY WRITER (round-33 review, P2). The pin filtered on
    # `ast.Assign`, and `verdict["record_only_reading"] += "…"` is an `AugAssign`,
    # `verdict.update(record_only_reading=…)` a `Call`, `verdict |= {…}` an `AugAssign` —
    # none is an `Assign`, so a guard whose own comment said "no concatenation, no branch,
    # no second renderer" saw exactly one writer while a `graph_max > 1000` branch appended
    # the round-30 `record_span` instruction on every feed above seq 1000 and the whole
    # suite read green (measured). The pin now asks what WRITES the key, not what one
    # node class looks like: every mutation of that subscript, and every `verdict.<x>(…)`
    # call that could carry the key, is counted — AugAssign included.
    def _is_reading_subscript(node: object) -> bool:
        return (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id == "verdict" and isinstance(node.slice, ast.Constant)
                and node.slice.value == "record_only_reading")

    record_tree = ast.parse(
        (REPO_ROOT / "tortoise" / "event_record.py").read_text(encoding="utf-8"))
    writers = []
    for node in ast.walk(record_tree):
        if isinstance(node, ast.Assign) and any(
                _is_reading_subscript(t) for t in node.targets):
            writers.append(("Assign", node))
        elif isinstance(node, ast.AnnAssign) and _is_reading_subscript(node.target):
            writers.append(("AnnAssign", node))
        elif isinstance(node, ast.AugAssign) and _is_reading_subscript(node.target):
            writers.append(("AugAssign", node))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and isinstance(node.func.value, ast.Name)
              and node.func.value.id == "verdict"
              and node.func.attr in {"update", "__setitem__", "setdefault"}
              and any(k.arg == "record_only_reading" for k in node.keywords)):
            writers.append((f"verdict.{node.func.attr}()", node))
    assert len(writers) == 1, (
        "the reading is written in "
        f"{[(kind, getattr(n, 'lineno', '?')) for kind, n in writers]} — one template, one "
        "writer; an `+=` or an `update()` is the second renderer a `format`-call pin cannot "
        "see, and it is how round-30's false `record_span` instruction came back")
    # ⛔ …AND EVEN THAT ENUMERATION IS ONE SPELLING SHORT (round-34 review, P2). The scan
    # above reads a mutation whose TARGET is the subscript, or a `verdict.<x>(...)` call
    # carrying the key as a KEYWORD — so `verdict |= {"record_only_reading": …}` (target
    # is `Name("verdict")`, key is a dict-literal key) and
    # `verdict.__setitem__("record_only_reading", …)` (positional, and `__setitem__` takes
    # no keywords at all, which made that arm DEAD CODE by construction) both walked
    # through, each re-publishing the round-30 `record_span` instruction from a branch
    # gated on a population no leg here holds (measured: `len(extra) > 3`, 46 passed).
    # A carrier list is always one step behind, so the question is no longer "which
    # shape writes it" but "how many places spell the KEY AT ALL": the literal appears
    # exactly once in the module — at the one assignment — and anything that reaches the
    # key must spell it, whatever the carrier.
    key_sites = [node.lineno for node in ast.walk(record_tree)
                 if isinstance(node, ast.Constant) and node.value == "record_only_reading"]
    assert key_sites == [writers[0][1].lineno], (
        f"the key is spelled in {len(key_sites)} places {key_sites} (the writer is at "
        f"line {writers[0][1].lineno}) — a second spelling is how a `|=`, an `update()` "
        "or a dict-literal re-publication comes back with every shape-specific pin green")
    # ⛔ …AND A SPELLING CAN BE COMPUTED (round-35 review, P2). `"record_only_" +
    # "reading"` is TWO `Constant` nodes, neither equal to the key — and the target of
    # such a mutation is a `BinOp` slice, which the `writers` scan above skips because it
    # requires the slice to BE the literal. So the pin reads the STRUCTURE instead of the
    # spelling: every expression this module can use as a verdict key — a subscript on
    # `verdict`, the keys of the initial literal, the RHS keys of `verdict |= {…}`, and
    # the keys passed to `verdict.update({…})` — must be a literal string, and every
    # literal must be one of the keys declared here. A computed key is then red by
    # construction, and a NEW key is red until it is declared deliberately.
    declared_keys = {
        "verdict", "graph_rows", "record_rows", "graph_total", "graph_max_seq",
        "graph_min_seq", "record_max_seq", "missing_types", "missing_event_ids",
        "extra_event_ids", "reason", "reordered_event_ids", "graph_by_type",
        "record_by_type", "record_only_reading", "unorderable_seqs",
    }
    # ⛔ …AND THE CARRIER LIST WAS STILL ONE SHORT — THREE TIMES (round-36 review, P2). The
    # collection above read `verdict` by NAME, from four statement shapes, and returned
    # `[]` for anything it could not parse, so all three of these were GREEN with the
    # harmful instruction re-published (measured):
    #   * `verdict.__setitem__(<key>, …)` — a positional key (the arm beside it, for
    #     `setdefault`, is positional; `__setitem__` was simply not in the set);
    #   * an ALIAS — `alias_v = verdict; alias_v[<key>] = …` (the subscript's value is not
    #     `Name("verdict")`), which is how a two-line edit defeats a name-based scan;
    #   * `verdict |= <name>` / `verdict.update(<name>)` — a non-`Dict` operand
    #     contributed NO keys and said nothing, i.e. it failed OPEN.
    # So: the set of names that ARE the dict is computed (including one-hop aliases), and
    # an operand whose keys cannot be read is a FAILURE, not an empty contribution.
    verdict_names = {"verdict"}
    bindings: list[tuple[str, ast.expr | None]] = []
    for node in ast.walk(record_tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            bindings.append((node.targets[0].id, node.value))
        elif (isinstance(node, (ast.AnnAssign, ast.NamedExpr))
              and isinstance(node.target, ast.Name)):
            bindings.append((node.target.id, node.value))
    growing = True
    while growing:              # transitive: `a = verdict; b = a; b[k] = …`
        growing = False
        for name, value in bindings:
            if (name not in verdict_names and isinstance(value, ast.Name)
                    and value.id in verdict_names):
                verdict_names.add(name)
                growing = True

    def _is_verdict(node: ast.expr | None) -> bool:
        return isinstance(node, ast.Name) and node.id in verdict_names

    def _dict_keys(operand: ast.expr | None, what: str) -> list[ast.expr]:
        if not isinstance(operand, ast.Dict):
            raise AssertionError(
                f"{what} merges a non-Dict operand ({ast.dump(operand) if operand else None}"
                ") — its keys cannot be read, so this scan cannot say which keys it adds; "
                "spell the keys in a literal here or extend this pin deliberately")
        # ⛔ …AND A `**` ENTRY IS AN UNREADABLE KEY TOO (round-37 review, P2). `ast.Dict.keys`
        # holds `None` for every `**splat`, and the filter that dropped those dropped the
        # FAIL-CLOSED promise with it: `verdict |= {**{"record_span": "…"}, …}` contributed
        # "no keys and no complaint", so an undeclared key re-publishing round-30's
        # `record_span` instruction shipped with 47 tests green (measured). A key this
        # scan cannot read is a failure, never an empty contribution.
        if any(key is None for key in operand.keys):
            raise AssertionError(
                f"{what} has a `**` entry, so some of its keys cannot be read — spell "
                "the keys in the literal, or extend this pin deliberately")
        return list(operand.keys)

    key_exprs: list[ast.expr] = []
    for node in ast.walk(record_tree):
        if isinstance(node, ast.Subscript) and _is_verdict(node.value):
            key_exprs.append(node.slice)
        elif (
            # ⛔ AN ANNOTATED LITERAL IS A LITERAL (round-38 review, P2). The initial dict is
            # written `verdict: dict[str, Any] = {…}`, which is an `ast.AnnAssign` — a SIBLING
            # of `ast.Assign`, not a subclass — so an arm that tested only `Assign` never
            # reached the statement shape the initial literal ACTUALLY uses. The `**`
            # fail-closed guard above was therefore unreachable THERE: a `**{"record_span": …}`
            # prepended to the initial literal published round-30's false instruction on every
            # verdict with 47 tests green (measured, and the exact harm the round-37 fix claims
            # to close). Both statement kinds are read now.
            (isinstance(node, ast.Assign) and len(node.targets) == 1
             and _is_verdict(node.targets[0]))
            or (isinstance(node, ast.AnnAssign) and node.value is not None
                and _is_verdict(node.target))
        ):
            # An ALIAS binding (`alias_v = verdict`) adds no keys of its own — the source
            # dict's keys were scanned where it was built — so it is skipped rather than
            # read as a literal. Without this the pin would refuse a legitimate alias with
            # "merges a non-Dict operand" (fail-closed, but a false block; measured by a
            # verifier). A mutation THROUGH the alias still lands on the subscript arm.
            if _is_verdict(node.value):
                continue
            key_exprs.extend(_dict_keys(node.value, "the initial verdict literal"))
        elif isinstance(node, ast.AugAssign) and isinstance(node.op, ast.BitOr) \
                and _is_verdict(node.target):
            key_exprs.extend(_dict_keys(node.value, "`verdict |= …`"))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and _is_verdict(node.func.value)
              and node.func.attr in {"update", "__setitem__", "setdefault"}
              and (node.args or node.keywords)):
            # ⛔ BOTH HALVES, AND NEITHER IS CONDITIONAL ON THE OTHER (round-37 review, P2,
            # twice). The first cut reached the keywords only from an `elif` that the
            # positional arm pre-empted, so `verdict.update({…}, record_span=…)` dropped
            # the keyword; folding the loop into the positional arm then made the keywords
            # reachable ONLY when a positional argument existed, so the SIMPLEST spelling —
            # `verdict.update(record_span="x")`, no positional at all — contributed zero
            # keys and raised nothing (measured GREEN against a HEAD that raised). The arm
            # is entered by EITHER shape now, and reads whichever it finds.
            if node.args:
                if node.func.attr == "update":
                    if len(node.args) > 1:
                        raise AssertionError(
                            "`verdict.update()` with more than one positional argument — "
                            "the extra operands' keys cannot be read")
                    key_exprs.extend(_dict_keys(node.args[0], "`verdict.update(…)`"))
                else:
                    key_exprs.append(node.args[0])           # positional key
            for kw in node.keywords:
                if kw.arg is None:
                    raise AssertionError(
                        f"`verdict.{node.func.attr}(**kwargs)` passes keys this scan "
                        "cannot read — spell them in the call, or extend this pin")
                if node.func.attr != "update":
                    raise AssertionError(
                        f"`verdict.{node.func.attr}()` takes no keyword keys — this call "
                        f"carries {kw.arg!r}, which the key scan cannot place")
                key_exprs.append(ast.Constant(value=kw.arg))
    computed = [node for node in key_exprs
                if not (isinstance(node, ast.Constant) and isinstance(node.value, str))]
    assert not computed, (
        "the module can use a COMPUTED expression as a verdict key "
        f"({[ast.dump(node) for node in computed]}) — a computed spelling is invisible to "
        "every literal-key pin here, and that is how round-30's false instruction returns")
    undeclared = {node.value for node in key_exprs} - declared_keys
    assert not undeclared, (
        f"a verdict key nobody declared: {sorted(undeclared)} — declare it here "
        "deliberately, so a new key is re-read as new behaviour")

    value = writers[0][1].value
    assert (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
            and value.func.attr == "format"
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == "RECORD_ONLY_READING"
            and sorted(k.arg for k in value.keywords) == ["count", "graph_min"]
            and not value.args), (
        "the reading is no longer `RECORD_ONLY_READING.format(count=…, graph_min=…)` — a "
        "branch, a concatenation or a second renderer at the call site is what the "
        f"template hash cannot see: {ast.dump(value)}")
    # …AND THE RENDERED TEXT IS CHECKED ON A POPULATION THE BRANCH WOULD HAVE FIRED ON, not
    # only on small-`graph_max` feeds: the reviewer's mutant opened at `graph_max > 1000`,
    # above every population in this file.
    big = er.compare([_row(1001, "a"), _row(1002, "b")],
                     [_row(900, "old", "Other"), _row(1001, "a"), _row(1002, "b")])
    assert big["verdict"] == "short"
    assert big["record_only_reading"] == er.RECORD_ONLY_READING.format(
        count=1, graph_min=1001), (
        "a purge on a feed above seq 1000 must render the same template and nothing "
        f"appended: {big['record_only_reading']!r}")

    purged_many = er.compare(
        [_row(1, "a")],
        [_row(1, "a"), _row(2, "b"), _row(3, "c"), _row(4, "d")])
    assert purged_many["record_only_reading"] == er.RECORD_ONLY_READING.format(
        count=3, graph_min=1), (
        "a multi-row purge renders something other than the template with its count: "
        f"{purged_many['record_only_reading']}")
    # ⛔ …AND THE COUNT IS `len(extra)`, NOT SOME OTHER QUANTITY THAT AGREES WITH IT ON
    # BOTH LEGS ABOVE (round-32 review, P1). Every population above puts its extras
    # above `graph_max`, so an interpolation counting "record rows above `graph_max`"
    # matched them and printed `the 0 extra row(s)` for a DEEP purge (measured green
    # before this leg existed). `purged_prefix` is the population where the two
    # quantities DIFFER: one extra row, below the graph's surviving minimum.
    purged_deep = er.compare([_row(5, "e"), _row(6, "f")],
                             [_row(1, "a"), _row(5, "e"), _row(6, "f")])
    assert purged_deep["record_only_reading"] == er.RECORD_ONLY_READING.format(
        count=1, graph_min=5), (
        "a purge whose extra row sits BELOW the graph's minimum must still count it and "
        f"name the graph's minimum: {purged_deep['record_only_reading']}")
    assert "run `record_span`" not in reading, reading
    # ⛔ …and it must NOT send the operator to `record_span`'s `min_seq`, which is the
    # RECORD's oldest row: every extra row is IN the record, so "absent seqs below
    # it" is false in exactly the purge case it would be asked about (round-2
    # review, P2). ⛔ `run \`record_span\`` alone pinned ONE PHRASING (round-28 review,
    # P2). The cardinality arm and the prohibition pin stay because they name WHY the
    # hash exists, so a re-cut that only bumps the hash still has to read them.
    assert reading.count("record_span") == 1, (
        "the reading mentions `record_span` more than once — the one allowed mention is "
        f"the prohibition, so a second is an INSTRUCTION: {reading}")
    assert "never against `record_span`'s `min_seq`" in reading, (
        "the reading must PROHIBIT comparing absences against `record_span`'s minimum, "
        f"not merely avoid one phrasing of the prohibition: {reading}")
    assert "graph_min_seq" in reading, reading
    # ⛔ NEITHER PURGE PATH'S CLAUSE WAS PINNED, AND THREE ROUNDS OF PINS WERE STILL NOT
    # BINDING (round-25/26/27 review). What each earlier cut learned, in order: pinning
    # the PATH NAMES let the conclusion go (`46 passed, 4 skipped`, measured); pinning the
    # bare CONCLUSIONS let the SUBJECTS be swapped — `purge_overflow` and `purge_expired`
    # traded places inside the rendered payload with every pinned substring still present,
    # so the guidance read as the exact inverse of what is true (`46 passed, 4 skipped`,
    # measured) — and let a direction flip (`ABOVE` → `BELOW`) through. So each assertion
    # below is a CONTIGUOUS SPAN that binds ONE subject to its OWN verb and conclusion.
    # ⚠️ That makes them brittle on purpose: a re-cut of the reading must re-pin, because
    # this is operator-facing guidance whose whole value is that it cannot rot silently.
    # ⚠️ The `(N)` interpolation is pinned elsewhere — `purged_prefix` asserts the rendered
    # `graph_min_seq` (5) — so a WHOLE-clause deletion reds there.
    assert ("`purge_overflow` deletes the OLDEST (`ORDER BY seq ASC`), so an absence "
            "ABOVE this verdict's `graph_min_seq`" in reading
            # ⛔ THE PREDICATE IS PART OF THE CONCLUSION (round-28 review, P1). The first
            # cut of this span stopped at the watermark, so the clause could be INVERTED
            # (“is not” → “IS something that path produces”) with the suite green — a
            # REGRESSION against the bare-substring pin it replaced, which caught it.
            # The span ends where the claim does.
            and "is not something THAT path produces" in reading), (
        "the reading must bound the OLDEST-first purge to its own conclusion — that an "
        f"absence ABOVE the watermark is NOT what THAT path produces: {reading}")
    assert ("`purge_expired` deletes on `ts`, and a caller-supplied `ts` need not agree "
            "with `seq` order, so THAT path CAN leave an absence above `graph_min_seq`: "
            "for it the `seq` test is the weaker signal, never the tie-breaker." in reading), (
        "the reading must bound the `ts` purge to ITS conclusion — that it CAN leave a "
        f"hole above the watermark, so `seq` is the weaker signal: {reading}")
    assert reading.index("purge_overflow") < reading.index("CAN leave an absence above"), (
        "each purge path must carry ITS OWN conclusion — the two clauses were swappable "
        f"with the bare-substring pins in place: {reading}")

    # ⛔ WHAT WAS ACTUALLY UNPINNED, MEASURED RATHER THAN PARAPHRASED (review round 24,
    # P2/P3). ⚠️ The pre-round-23 tree did NOT short-circuit everywhere — `permuted`,
    # `mapped` and `collapsed` each carried an extra and suppressed through ONE other
    # arm, so `bool(missing_types)` and the collapse guard were already isolated; an
    # earlier cut of this comment claimed "EVERY leg suppressed through `bool(missing)`
    # or carried no extras", which is false on that tree (round-9 review, P3). What was
    # genuinely unpinned is narrower and was MEASURED: deleting `graph_max > record_max`
    # changed nothing (`46 passed`) — that conjunct is the BELT, implied once the
    # population is pairable (`event_record.py` says so beside it) — while deleting
    # `bool(verdict["missing_types"])` red the row through `mapped`.
    # The two legs below carry EXTRAS **and** exactly one deficit each, which is what
    # isolates `bool(missing)` and `bool(reordered)` specifically. Coverage by leg:
    # `bool(missing_types)` -> `mapped`; collapse guard -> `collapsed` (extra 1, collapse
    # the only deficit). ⛔ NOT `duplicated`, which has NO extras and therefore
    # short-circuits on the first conjunct before `coverage_deficit` is read at all
    # (round-9 review, P3). ⛔ An earlier cut of THIS comment claimed `missing_types` was a
    # subset of the `event_id` arms "by construction" — measurably FALSE (graph
    # `a@1 PointRetracted, b@2` against record `a@1 EntityMutated, b@2, c@3` reads
    # missing 0, reordered 0, `graph_max` 2 <= `record_max` 3, with `missing_types` the
    # only deficit (that is the `mapped` leg below). A comment that reads as diligence
    # over an arm nobody measured is this PR's most recurrent defect.
    gap_with_extras = er.compare([_row(1, "a"), _row(2, "b")],
                                 [_row(1, "a"), _row(3, "c")])
    assert gap_with_extras["verdict"] == er.SHORT, gap_with_extras
    assert (gap_with_extras["extra_event_ids"],
            gap_with_extras["missing_event_ids"]) == (1, 1), gap_with_extras
    assert not gap_with_extras["missing_types"], gap_with_extras
    assert not gap_with_extras["reordered_event_ids"], gap_with_extras
    assert "record_only_reading" not in gap_with_extras, gap_with_extras
    permuted_with_extras = er.compare([_row(1, "a"), _row(2, "b")],
                                      [_row(2, "a"), _row(3, "b"),
                                       _row(4, "c")])
    assert permuted_with_extras["reordered_event_ids"] == 2, permuted_with_extras
    assert permuted_with_extras["missing_event_ids"] == 0, permuted_with_extras
    assert "record_only_reading" not in permuted_with_extras, permuted_with_extras
    # ⛔ THIS LEG PINS ONLY THE VERDICT, NOT THE READING (review round 25, P3): with no
    # extra row, `if extra and not coverage_deficit` refuses publication before the
    # suppressor is consulted, so a `"record_only_reading" not in` clause here would be
    # dead. `gap_with_extras` is the leg that carries that pin.
    gap = er.compare([_row(1, "a"), _row(2, "b")], [_row(1, "a")])
    assert gap["verdict"] == er.SHORT, gap
    permuted = er.compare([_row(1, "a"), _row(2, "b")],
                          [_row(2, "a"), _row(1, "b"), _row(3, "c")])
    assert permuted["verdict"] == er.SHORT, permuted
    assert permuted["extra_event_ids"] == 1 and permuted["reordered_event_ids"] == 2, permuted
    assert "record_only_reading" not in permuted, permuted
    mapped = er.compare([_row(1, "a", "PointRetracted"), _row(2, "b")],
                        [_row(1, "a", "EntityMutated"), _row(2, "b"), _row(3, "c")])
    assert mapped["verdict"] == er.SHORT, mapped
    assert mapped["extra_event_ids"] == 1 and mapped["missing_types"] == ["PointRetracted"], mapped
    assert "record_only_reading" not in mapped, mapped

    # …and NO extras at all publishes nothing: two graph rows sharing one
    # `event_id` is `short` by count, but the reading would then say "0 extra
    # row(s) ... nothing is missing", which is an absurdity an operator would act on.
    duplicated = er.compare([_row(1, "a"), _row(2, "b"), _row(2, "b")],
                            [_row(1, "a"), _row(2, "b")])
    assert duplicated["verdict"] == er.SHORT, duplicated
    assert "record_only_reading" not in duplicated, duplicated

    # ⛔ THE `graph_max` ARM IS NOT IMPLIED FOR A DEGENERATE POPULATION (round-3
    # review, F1 — measured). `missing`/`reordered` are computed over a dict keyed by
    # `event_id` (last wins) while `graph_max` is over the FULL population, so a graph
    # row at a HIGH `seq` sharing an `event_id` with a lower row is invisible to both:
    # graph `a@9` then `a@1` against record `a@1, b@2` reads missing 0, reordered 0,
    # extra 1 — and without the `graph_max` arm the reading would claim "every graph
    # row is present at its own `seq`" over a graph coordinate that is ABSENT.
    degenerate = er.compare(
        [{"seq": 9, "event_id": "a", "type": "T"},
         {"seq": 1, "event_id": "a", "type": "T"}],
        [{"seq": 1, "event_id": "a", "type": "T"},
         {"seq": 2, "event_id": "b", "type": "T"}])
    assert degenerate["verdict"] == er.SHORT, degenerate
    assert degenerate["graph_max_seq"] == 9 > degenerate["record_max_seq"] == 2, degenerate
    assert degenerate["missing_event_ids"] == 0, degenerate
    assert "record_only_reading" not in degenerate, (
        "a graph coordinate absent above the record's maximum was annotated as "
        f"'every graph row is present': {degenerate}")

    # ⛔ THE COLLAPSE ITSELF IS THE GUARD, not the maximum (round-4 review, R1): the
    # same hidden-`event_id` shape with the hidden row BELOW the record's maximum is
    # invisible to `missing`, to `reordered` AND to `graph_max > record_max` — measured
    # graph `a@9, a@1` against record `a@1, b@100` — so a collapsed population must be
    # refused the "every graph row is present" clause outright.
    collapsed = er.compare(
        [{"seq": 9, "event_id": "a", "type": "T"},
         {"seq": 1, "event_id": "a", "type": "T"}],
        [{"seq": 1, "event_id": "a", "type": "T"},
         {"seq": 100, "event_id": "b", "type": "T"}])
    assert collapsed["verdict"] == er.SHORT, collapsed
    assert collapsed["graph_max_seq"] == 9 < collapsed["record_max_seq"] == 100, collapsed
    assert "record_only_reading" not in collapsed, (
        f"a COLLAPSED graph population was annotated as complete: {collapsed}")

    # ⛔ `graph_min_seq` COMES FROM THE GRAPH, not the record (round-4 review, R2): the
    # two minima coincide in every other case above, so this is the population that
    # tells them apart (graph `5, 6` vs record `1, 5, 6`).
    purged_prefix = er.compare([_row(5, "e"), _row(6, "f")],
                               [_row(1, "a"), _row(5, "e"), _row(6, "f")])
    assert purged_prefix["verdict"] == er.SHORT, purged_prefix
    assert purged_prefix["record_only_reading"], purged_prefix
    assert purged_prefix["graph_min_seq"] == 5, (
        "`graph_min_seq` was taken from the RECORD population (its minimum is 1): "
        f"{purged_prefix}")
    # ⛔ THE NUMBER AN OPERATOR READS, not just the field (round-5 review, P3): an
    # f-string edit that interpolated the RECORD's minimum would keep the field
    # correct and hand an operator the wrong comparison.
    assert "graph_min_seq` (5)" in purged_prefix["record_only_reading"], (
        f"the reading interpolated some other minimum: "
        f"{purged_prefix['record_only_reading']}")


def test_an_empty_record_is_no_verdict_not_a_shortfall():
    """The mis-typed-tenant / never-armed case must not read as "backfill me"."""
    graph = [_row(1, "a")]
    verdict = er.compare(graph, [])
    assert verdict["verdict"] == er.NO_VERDICT
    assert "tenant/arming question" in verdict["reason"]


def test_an_empty_graph_is_no_verdict_not_coverage():
    """The purged / mistyped-graph case: nothing to cover is not "covered"."""
    verdict = er.compare([], [_row(1, "a")])
    assert verdict["verdict"] == er.NO_VERDICT
    assert "GRAPH feed is empty" in verdict["reason"]


def test_a_walk_that_contradicts_the_graphs_own_count_is_no_verdict():
    """#9025/#3.1's rule: a walk that cannot prove it reached the end certifies nothing.

    The total is read BEFORE the walk, so a row appended in the tail window (or
    deleted by a retention purge after being read) makes them disagree — and the
    honest answer to "did I see the whole feed" is then "no", never "covered".
    """
    graph = [_row(1, "a")]
    verdict = er.compare(graph, [_row(1, "a")], graph_total=2)
    assert verdict["verdict"] == er.NO_VERDICT
    assert "could not prove it reached the end" in verdict["reason"]


def test_a_floorable_graph_total_is_refused_rather_than_converted():
    """⛔ `int(graph_total)` CONVERTED THE WALK'S OWN PROOF (round-34 review, P3).

    The caller's independently-measured total is the ONLY evidence that a walk reached
    the end of the feed, so a total the caller never actually stated cannot stand as
    that evidence: `2.5` — and `2.9` — converted to 2 and certified `covered` over a
    walk whose length was never asserted, `True` became 1, and `float("inf")` escaped
    as an uncaught `OverflowError`. The module already refuses exactly these inputs by
    name on its other doors (`record_rows(limit=2.9)`, `_seq`/`#8447`), so this door is
    held to the same rule instead of converting. ⛔ The rule is decided by VALUE, never
    by spelling: `2.0` and `"2"` DO name the same count as `2` and still certify
    `covered` (asserted at the bottom, so this test cannot be misread as "a string
    total is refused").
    """
    graph = [_row(1, "a"), _row(2, "b")]
    for floored in (2.5, 2.9, True, float("inf"), "two"):
        verdict = er.compare(graph, [dict(row) for row in graph], graph_total=floored)
        assert verdict["verdict"] == er.NO_VERDICT, (
            f"graph_total {floored!r} was CONVERTED into the walk's proof: {verdict}")
        assert "is not an integer COUNT" in verdict["reason"], verdict
    # ⛔ THE MESSAGE MUST NAME THE RIGHT CAUSE (round-2 review of this head, P3). `True`
    # IS a whole number; it is refused because `_seq` refuses a `bool` BY NAME. The
    # phrase asserted is therefore the one the message now uses for both arms, and the
    # bool arm is asserted on its own so the wording cannot drift back to the false one.
    assert "a `bool` is refused" in er.compare(
        graph, [dict(row) for row in graph], graph_total=True)["reason"]
    # ⛔ AND THE ARM THAT IS NEITHER A BOOL NOR A NUMBER AT ALL (round-3 review, P3):
    # `_seq` refuses an unparseable value too, so the message must name a cause that
    # applies to it rather than only the bool and the fractional ones.
    assert "cannot read as an integer" in er.compare(
        graph, [dict(row) for row in graph], graph_total="two")["reason"]
    # …and the same arm must be TRUE of a value that IS a number and is still refused
    # (`_seq` refuses a `Decimal` by name; `"not a number at all"` was the round-3
    # wording and was FALSE for exactly these — round-4 review, P3).
    assert "cannot read as an integer" in er.compare(
        graph, [dict(row) for row in graph],
        graph_total=decimal.Decimal("2"))["reason"]
    # …and a total that IS a whole number still has to agree with the walk, or the
    # walk cannot claim it reached the end (the leg above).
    assert er.compare(graph, [dict(row) for row in graph],
                      graph_total=2)["verdict"] == er.COVERED
    assert er.compare(graph, [dict(row) for row in graph],
                      graph_total=3)["verdict"] == er.NO_VERDICT
    # 2.0 and "2" name the same count as 2 — this module's ONE number rule (`_seq`)
    # decides by the VALUE, never by the spelling, so the integral spellings pass while
    # a fractional one, a bool and an infinity are refused by name.
    for same in (2.0, "2"):
        assert er.compare(graph, [dict(row) for row in graph],
                          graph_total=same)["verdict"] == er.COVERED, (
            f"graph_total {same!r} names the same count as 2 and must be accepted")


def test_a_non_numeric_seq_cannot_be_coerced_into_agreement():
    """A coordinate the store admits but nothing can ORDER is a NO-VERDICT.

    A `seq` stored as a string is one of the three shapes that make an empty page
    indistinguishable from the end of the feed. Coercing it to `0` would merge it
    into the front of the order and could certify a short record as covered; the
    first cut returned the RAW value instead, which made `max()` raise `TypeError`
    over a MIXED population (review finding 3) — a census that tracebacks cannot
    gate anything. `None` fails closed to `no_verdict`.
    """
    graph = [{"seq": "abc", "event_id": "a", "type": "T"}]
    record = [{"seq": 0, "event_id": "a", "type": "T"}]
    assert er.compare(graph, record)["verdict"] == er.NO_VERDICT, (
        "an unparseable coordinate was coerced into agreement")
    # The mixed population is the reachable shape, and it is the one that used to
    # raise: `max([5, 'abc'])` is a TypeError, not a verdict.
    mixed = [{"seq": 5, "event_id": "a", "type": "T"},
             {"seq": "abc", "event_id": "b", "type": "T"}]
    verdict = er.compare(mixed, [dict(row) for row in mixed])
    assert verdict["verdict"] == er.NO_VERDICT and verdict["unorderable_seqs"] == 2, verdict
    assert "cannot be ordered" in verdict["reason"]
    # `bool` is an `int` subclass, so `True` must not order as 1 — the same trap
    # `event_store.read_after` names for its own `limit`.
    assert er.compare([{"seq": True, "event_id": "a", "type": "T"}],
                      [{"seq": True, "event_id": "a", "type": "T"}])["verdict"] == er.NO_VERDICT
    # ⛔ A NON-FINITE FLOAT IS A NO-VERDICT, NOT A TRACEBACK (review round 3,
    # finding 1a). `int(float("inf"))` raises `OverflowError`, which is neither a
    # `TypeError` nor a `ValueError` — it escaped this module and crashed the census.
    for bad in (float("inf"), float("-inf"), float("nan")):
        row = [{"seq": bad, "event_id": "a", "type": "T"}]
        assert er.compare(row, [dict(r) for r in row])["verdict"] == er.NO_VERDICT, bad
    # ⛔ A FRACTIONAL COORDINATE IS NOT FLOORED (review round 3, finding 1b).
    # `int(3.5) == 3`, so the two populations below used to compare EQUAL and
    # certify `covered` across a 0.5 mismatch — a subscriber parked at 3.4 is
    # served the 3.5 row by the graph and skipped by the record. The shape is
    # MEASURED in this repo: `tests/test_8098_webhook_retry_sweep.py` seeds
    # `e.seq = 3.5` deliberately and rules it must never be floored.
    fractional = er.compare([{"seq": 3.5, "event_id": "a", "type": "T"}],
                            [{"seq": 3, "event_id": "a", "type": "T"}])
    assert fractional["verdict"] == er.NO_VERDICT, (
        "a 0.5 coordinate mismatch was truncated into agreement")
    assert fractional["unorderable_seqs"] == 1
    # …and an INTEGRAL float names the same cursor as the integer it spells, the
    # same rule a numeric string gets.
    assert er.compare([{"seq": 4.0, "event_id": "a", "type": "T"}],
                      [{"seq": 4, "event_id": "a", "type": "T"}])["verdict"] == er.COVERED
    numeric = [{"seq": "5", "event_id": "a", "type": "T"}]
    assert er.compare(numeric, [{"seq": 5, "event_id": "a", "type": "T"}])["verdict"] == er.COVERED, (
        "a numeric string names the same cursor as the integer it spells")


# ════════════════════════════════════════════════════════════════════════════
# 5. The home is a STORE, not a projection — #4664 made executable
# ════════════════════════════════════════════════════════════════════════════
def test_the_record_home_is_not_on_the_projection_path():
    """Registering it in `NODE_TABLES` would let a rebuild RESURRECT the shape.

    `cache_projection.read_record_view` builds a record view for every label it
    is asked for, and `rebuild_from_record` materialises that INTO the graph —
    while `#4664` requires a rebuild to leave this shape EMPTY and carry only
    the watermark. The absence is therefore a correctness invariant.
    """
    from tortoise import cache_projection
    from tortoise import record_projection as rp

    assert "GraphEvent" not in rp.NODE_TABLES, (
        "the change feed's home is a STORE: a NODE_TABLES entry makes a "
        "record-sourced rebuild resurrect the shape (#4664)")
    assert "graph_event" not in {table for table, _pinned in rp.NODE_TABLES.values()}
    assert "GraphEvent" not in cache_projection.KEY_PROPERTY, (
        "the record's key contract is (label, key); this shape has no such key")
    assert "graph_event" in rp.THE_RECORD_TABLES, (
        "the dump, the manifest column pin and the tenancy census all resolve "
        "this tuple — an unlisted table is a backup that silently drops it")
    assert "20261201000001_record_graph_event.sql" in rp.RECORD_MIGRATIONS
    # The label CHECK in the identity substrate is the third lock: it excludes
    # the label, so a `node_identity` row for this shape cannot exist at all.
    ddl = (REPO_ROOT / "supabase" / "migrations"
           / "20261012000001_record_event_stream.sql").read_text(encoding="utf-8")
    check = re.search(r"node_label\s+text NOT NULL CHECK \(node_label IN \(([^)]*)\)", ddl)
    assert check, "the identity substrate's label CHECK moved — re-derive this pin"
    assert "GraphEvent" not in check.group(1)


def test_the_migration_declares_the_key_contract_the_store_actually_keeps():
    """`event_id` is the identity; `seq` is a coordinate with an INDEX, not a key.

    A unique `seq` would refuse a row the graph accepted (the graph has an index
    and not a constraint) — inventing a coverage hole for tidiness.
    """
    sql = MIGRATION.read_text(encoding="utf-8")
    # ⛔ A COMMENT IS NOT DDL, AND THIS FILE'S OWN HEADER PROVES IT (round-2 review of
    # this head, P2). The key pin read the RAW text, and the migration's header comment
    # at line 37 spells `PRIMARY KEY (org_id, graph_id, event_id)` verbatim — so
    # DELETING the key from the `CREATE TABLE` left this pin GREEN (measured: the eight
    # directly relevant hermetic files, ~430 tests, zero new failures against a
    # baseline of 28 pre-docs / 3 full-docs archive failures). Every scan below
    # therefore reads the comment-stripped text, through the SAME lexer
    # `test_a_block_comment_is_whitespace_so_the_tokens_around_it_do_not_merge` pins,
    # and NOT a filter that only drops lines beginning with `--` — an INLINE comment
    # walks straight past that one.
    # ⛔ A LITERAL IS NOT DDL EITHER (round-2 review of this head, P2). `_strip_sql_comments`
    # keeps literal BODIES on purpose — several pins READ them (`EXECUTE 'GRANT …'`, the
    # notice strings) — so a DDL scan built on it alone still accepts PROSE: this
    # migration's own `COMMENT ON TABLE … IS '… PK is the STORE''s identity …'` contains
    # the words a key declaration is spelled with, so deleting the real PK, FK, RLS
    # enablement AND `idx_graph_event_seq` and pasting those four phrases into that one
    # comment left the whole file green (measured: 48 passed, 4 skipped). The four
    # POSITIVE assertions below ("is this form declared?") therefore read `ddl`, where
    # prose cannot satisfy them.
    ddl = _strip_sql_literals(_strip_sql_comments(sql)).lower()
    # ⛔ AND THE ONE PROHIBITION NEEDS THE OPPOSITE VIEW (round-3 review, P2). Dropping
    # literals BLINDERS a prohibition instead of strengthening it, because this migration
    # issues real DDL through `EXECUTE '…'` inside its `DO $$ … $$` blocks:
    # `EXECUTE 'CREATE UNIQUE INDEX … ON public.graph_event (org_id, graph_id, seq)'` sits
    # in a literal, and the stripped view could not see it — measured: the whole file
    # stayed GREEN (49 passed, 4 skipped) with that index added to the app-role block.
    # So "is this form declared ANYWHERE?" reads the literal-KEEPING view, where an
    # executed body cannot hide. Comments are stripped from BOTH.
    executed = _strip_sql_comments(sql).lower()
    assert "primary key (org_id, graph_id, event_id)" in ddl, (
        "the record home's identity is `(org_id, graph_id, event_id)` — the STORE's key, "
        f"and it must be declared as DDL, not merely named in a comment: {ddl!r}")
    # ⛔ SQL KEYWORDS ARE CASE-INSENSITIVE, AND COMMENTS ARE NOT DDL (round-30 review,
    # P2). This pin scanned the raw file for the UPPERCASE keyword, so a lowercase
    # `create unique index … (org_id, graph_id, seq)` — the same constraint — kept the
    # whole file green while the mirror began refusing rows the graph accepted.
    # Lowercasing the RAW text instead FALSE-REDS on this file's own header prose
    # (“A unique `seq` here would make the mirror refuse…”), so the comments are
    # stripped FIRST (by the lexer, above) and the scan reads what would execute.
    # ⛔ PROHIBIT THE MECHANISM, NOT AN ORDERING (round-31 review, P2). Round 30 made
    # this case-insensitive but kept `unique` … `seq` in that ORDER, so the ordinary
    # column-level spelling — `seq bigint NOT NULL CHECK (seq >= 0) UNIQUE`, whose only
    # `unique` comes AFTER the only `seq` — stayed green, and the harm is the one this
    # pin names: the mirror refusing a row its authority holds (the graph itself admits
    # a duplicated `(seq, event_id)`). The PRIMARY KEY is this table's ONLY key, so ANY
    # second uniqueness declaration is the error, whatever order it is spelled in.
    assert "unique" not in executed, (
        "the record home declares uniqueness somewhere other than its PRIMARY KEY — "
        "`seq` must not be unique (the graph does not enforce that, and the mirror must "
        f"not refuse a row its authority holds): {executed!r}")
    for index in ("idx_graph_event_seq", "idx_graph_event_type_seq", "idx_graph_event_ts"):
        assert index in ddl, f"{index} is the ordered scan the census found"
    assert "enable row level security" in ddl, "a record table without RLS is a hole"
    assert "foreign key (org_id, graph_id) references public.graphs (org_id, id)" in ddl


def _strip_sql_comments(source: str) -> str:
    """`source` with every comment removed, and nothing else touched.

    ⛔ A COMMENT IS A LEXICAL FACT, NOT A REGEX (round-36 review, P2). The first cut
    dropped whole lines that began with `--`, which let an INLINE comment hide a form
    from the DDL scan; the second cut stripped from the first `--` on every line, which
    CUT THROUGH string literals and `$tag$` bodies — so a migration whose notice text
    contained `--` lost the DDL that followed it on that line, turning a red into a
    green (measured). This walks the text once, tracking the four quoting forms
    PostgreSQL actually has, and only treats comment markers as comments outside all
    of them:

    * `'…'` with `''` doubling;
    * `E'…'` (and `e'…'`), where a BACKSLASH escapes and `''` also doubles — miss it and
      an escaped quote ends the literal early, so the NEXT `--` on the line deletes real
      DDL (round-37 review, P3: measured);
    * `$tag$…$tag$`, including an empty tag (`$$`) and distinct nested tags;
    * `"…"` quoted identifiers, with `""` doubling — the same failure as `E'…'` was
      measured for a `"--"` identifier (round-37 review, P3);
    * `/* … */` block comments, WITH the subtlety that PostgreSQL nests them: an
      apostrophe inside one must not open a literal (round-37 review, P3: measured).

    Line ends are preserved so the whitespace collapse downstream still sees word
    boundaries. The point of the walk is that the comment in this docstring — "nothing
    inside a literal is ever cut" — is TRUE of every form the engine admits, not of the
    two forms the first cut happened to think of.
    """
    out: list[str] = []
    index, quote, escaped, block_depth = 0, None, False, 0
    while index < len(source):
        if block_depth:
            if source.startswith("/*", index):
                block_depth += 1
                index += 2
            elif source.startswith("*/", index):
                block_depth -= 1
                index += 2
                # ⛔ A BLOCK COMMENT IS WHITESPACE, NOT NOTHING (round-39 review, P2).
                # PostgreSQL treats a comment as a separator, so DELETING it merges the
                # tokens on either side and a real form disappears before the scans below:
                # `DELETE/* x */FROM public.graph_event;` stripped to `DELETEFROM …`, which
                # matches no pattern — a real purge was invisible and this pin stayed GREEN
                # over it (measured; the same class `record_projection._strip_sql_comments`
                # records as its round-9 P2 for `DROP/* … */CONSTRAINT`). Production emits
                # one space for every removed comment; this replica now does the same for
                # block comments, and a `--` comment is already separated by the newline it
                # leaves behind.
                out.append(" ")
            else:
                if source[index] == "\n":
                    out.append("\n")
                index += 1
            continue
        if quote is None:
            if source.startswith("--", index):
                while index < len(source) and source[index] != "\n":
                    index += 1
                continue
            if source.startswith("/*", index):
                block_depth = 1
                index += 2
                continue
            tag = re.match(r"\$[A-Za-z_0-9]*\$", source[index:])
            if tag:
                quote = tag.group(0)
                out.append(quote)
                index += len(quote)
                continue
            # ⛔ `E'…'` IS A TOKEN, NOT A LETTER (round-38 review, P3). Without a token-start
            # requirement, any literal whose PRECEDING token merely ENDS in e/E was misread as
            # an escape string — `date'…'` (a real typed literal) and `LIKE'a\'…'` both are.
            # The `\` then escapes a quote that PostgreSQL does not treat as escaped, the
            # literal over-extends, the NEXT quote closes it, and the `--` inside that literal
            # deletes real DDL from the scan (measured: `LIKE'a\' AND type <> 'b -- c');
            # CREATE TRIGGER …` lost the trigger, i.e. a fail-open).
            if (source[index] in "eE" and source[index + 1:index + 2] == "'"
                    and (index == 0
                         or not (source[index - 1].isalnum() or source[index - 1] in "_$"))):
                quote, escaped = "'", True
                out.append(source[index:index + 2])
                index += 2
                continue
            if source[index] in "'\"":
                quote = source[index]
        elif quote in {"'", '"'}:
            if escaped and source[index] == "\\":
                out.append(source[index:index + 2])
                index += 2
                continue
            if source[index] == quote:
                if source[index + 1:index + 2] == quote:
                    out.append(quote * 2)
                    index += 2
                    continue
                quote, escaped = None, False
        elif source.startswith(quote, index):
            out.append(quote)
            index += len(quote)
            quote = None
            continue
        out.append(source[index])
        index += 1
    return "".join(out)


def _strip_sql_literals(source: str) -> str:
    """`source` with every STRING LITERAL body removed and replaced by one space.

    ⛔ A LITERAL IS NOT DDL, AND THE COMMENT STRIP IS NOT ENOUGH (round-2 review of
    this head, P2). `_strip_sql_comments` keeps literal bodies on purpose — other pins
    READ them (the `EXECUTE 'GRANT …'` bodies, the notice strings) — so a DDL scan
    built on it alone is still satisfiable by PROSE. Measured: this migration's own
    `COMMENT ON TABLE … IS '… PK is the STORE''s identity (event_id …) …'` names the key,
    so DELETING the real PK, the FK, the RLS enablement and `idx_graph_event_seq` and
    pasting those four phrases into that one comment left the file GREEN (48 passed,
    4 skipped). The DDL scans take this strip as well, which can only strengthen them.

    The separator is a SPACE, not nothing, for the reason `test_a_block_comment_is_
    whitespace_so_the_tokens_around_it_do_not_merge` pins for comments: removing a token
    outright merges its neighbours (`EXECUTE'GRANT'` -> `EXECUTEGRANT`). The four
    PostgreSQL quoting forms are tracked exactly as the comment strip tracks them, so a
    `$$` body cannot be closed early by a `$` inside it and an `E'…'` backslash escape
    cannot end its literal on the wrong quote.
    """
    out: list[str] = []
    index, quote, escaped = 0, None, False
    while index < len(source):
        char = source[index]
        if quote is None:
            tag = re.match(r"\$[A-Za-z_0-9]*\$", source[index:])
            if tag:
                quote = tag.group(0)
                index += len(quote)
                out.append(" ")
                continue
            if (char in "eE" and source[index + 1:index + 2] == "'"
                    and (index == 0
                         or not (source[index - 1].isalnum() or source[index - 1] in "_$"))):
                quote, escaped = "'", True
                index += 2
                out.append(" ")
                continue
            if char in "'\"":
                quote = char
                index += 1
                out.append(" ")
                continue
            out.append(char)
            index += 1
            continue
        if quote in {"'", '"'}:
            if escaped and char == "\\":
                index += 2
                continue
            if char == quote:
                if source[index + 1:index + 2] == quote:
                    index += 2
                    continue
                quote, escaped = None, False
                index += 1
                continue
            index += 1
            continue
        if source.startswith(quote, index):
            index += len(quote)
            quote = None
            continue
        index += 1
    return "".join(out)


def test_the_literal_strip_removes_bodies_and_keeps_the_tokens_apart():
    """The literal strip is what makes the DDL scans unsatisfiable by prose.

    Pinned so a later "simplification" cannot turn it back into a scan of the raw text,
    and so the separator rule holds for the two shapes that matter here.
    """
    # The harm this exists to close: prose inside a literal satisfying a DDL scan.
    assert "primary key" not in _strip_sql_literals(
        "COMMENT ON TABLE t IS 'primary key (a, b)';").lower()
    # A body is GONE even when it is real SQL text — the DDL scans read the OUTSIDE only
    # (the pins that need `EXECUTE 'GRANT …'` bodies use the comment strip, not this one).
    assert "grant" not in _strip_sql_literals("EXECUTE 'GRANT SELECT ON t';").lower()
    # …and the tokens LEFT BEHIND do not merge — a removed literal separates, exactly as a
    # removed comment does.
    assert "execute ::text" in " ".join(
        _strip_sql_literals("EXECUTE'x'::text;").lower().split())
    # `$$` bodies and `E'…'` backslash escapes close on their OWN terminator, not on a `$`
    # or a backslash that appears inside them.
    assert "begin null" not in _strip_sql_literals("DO $$ BEGIN NULL; END $$;").lower()
    assert "x" not in _strip_sql_literals(r"SELECT E'a\'x';").lower()


def test_the_unique_prohibition_reads_the_literal_keeping_view():
    """A PROHIBITION must not be scanned where `EXECUTE '…'` bodies are invisible.

    ⛔ THE TWO VIEWS EXIST FOR OPPOSITE REASONS (round-3 review, P2). A positive
    assertion ("is this form declared?") needs prose to be invisible, so it reads the
    literal-stripped view. A prohibition ("is this form declared ANYWHERE?") needs
    EXECUTED BODIES to be visible, so it reads the literal-keeping one. This migration
    issues its DDL through `EXECUTE '…'` inside `DO $$ … $$` blocks, so a
    literal-dropping scan of the prohibition let a real
    `CREATE UNIQUE INDEX … (org_id, graph_id, seq)` through WITH THE FILE GREEN (measured:
    49 passed, 4 skipped) — the coverage hole the prohibition exists to catch.
    """
    source = "DO $$ BEGIN EXECUTE 'CREATE UNIQUE INDEX i ON t (a)'; END $$;"
    assert "unique" in _strip_sql_comments(source).lower()
    assert "unique" not in _strip_sql_literals(_strip_sql_comments(source)).lower()


def test_a_block_comment_is_whitespace_so_the_tokens_around_it_do_not_merge():
    """The strip REPLACES a comment, it does not DELETE it.

    ⛔ An instrument that fails open is worse than no instrument: every scan built on
    `_strip_sql_comments` below reads the stripped text, so a strip that merges the
    tokens around a comment makes a REAL purge or trigger invisible to all of them at
    once, silently. PostgreSQL treats a comment as whitespace, and so must this — the
    shapes pinned here are the two that matter to this file's pins.
    """
    for source, expected in (
        ("DELETE/* probe */FROM public.graph_event;", "delete from"),
        ("CREATE/* probe */TRIGGER t AFTER INSERT ON g EXECUTE FUNCTION f();",
         "create trigger"),
        # A `--` comment is separated by the newline it leaves behind; pinned so the
        # rule "every removed comment separates tokens" holds for BOTH kinds.
        ("DELETE -- probe\nFROM public.graph_event;", "delete \nfrom"),
    ):
        assert expected in _strip_sql_comments(source).lower(), (
            f"stripping {source!r} merged the tokens around its comment: "
            f"{_strip_sql_comments(source)!r} does not contain {expected!r}")


def test_the_home_carries_no_cap_and_no_retention_rule():
    """The route's own out-of-scope list, made checkable: this migration adds none.

    A cap or a retention window here would be a SECOND policy competing with
    `#13084`'s, decided by a migration nobody reviews as policy.
    """
    # ⛔ COMMENTS ARE NOT DDL. The migration explaining WHY there is no retention
    # rule is not a retention rule, so the scan drops comments — ALL of them, not just
    # the lines that begin with one (round-35 review, P2). Filtering on
    # `line.lstrip().startswith("--")` left every INLINE `--` comment in place, and
    # because the text is whitespace-collapsed afterwards, one of those sat between
    # `CREATE` and `CONSTRAINT TRIGGER`, hiding a deferred floor trigger from every
    # scan below — `assert not forms` fails OPEN on an empty match, so nothing else
    # caught it. Inline `--` comments are ordinary migration style in this repo (74 of
    # them under `supabase/migrations/`), so this is a live shape, not a hypothetical.
    # ⛔ …AND A `--` INSIDE A STRING IS NOT A COMMENT (round-36 review, P2 — a REGRESSION
    # the round-35 strip introduced). `re.sub(r"--[^\n]*", "", line)` cut from the FIRST
    # `--` on a line, so a benign notice string ('note: a -- b') swallowed the rest of
    # that line — including real DDL — and turned a RED into a GREEN for exactly the
    # trigger forms rounds 33-34 closed (measured: the OLD whole-line filter reported
    # `forms = ['trigger']`, the round-35 strip reported `[]`). The strip is a small
    # scanner now — `_strip_sql_comments`, whose docstring lists the FOUR quoting forms
    # it tracks (`'…'` with `''` doubling, `E'…'` with backslash escapes, `"…"` with `""`
    # doubling, `$tag$…$tag$`) plus nested `/* … */` blocks — so nothing inside a literal
    # is ever cut, and the separate `'--`/`--'` guard is unnecessary (it also fired on a
    # COMMENT that merely mentioned the shape, a false positive with no DDL behind it).
    raw = _strip_sql_comments(MIGRATION.read_text(encoding="utf-8")).lower()
    # ⛔ A LINE BREAK IS NOT A NEW STATEMENT (round-29 review, P2). Joining the lines
    # with `\n` left every MULTI-WORD token line-local, so a DDL-formatted
    # `DELETE\n    FROM` (or a double space) walked straight through `"delete from"` —
    # measured green on a real purge. Whitespace is collapsed before scanning, and the
    # comparisons are matched as FORMS rather than one spelling each: a window can be
    # spelled `BETWEEN`, with `>=`, or with the operator on its own line.
    sql = " ".join(raw.split())
    # ⛔ A RETENTION WINDOW NEED NOT USE ANY OF THE OBVIOUS WORDS (round-28 review,
    # P2): adding `AND recorded_at > now() - interval '30 days'` to the read policy's
    # `USING (...)` left the older scan green, because an RLS predicate carries no
    # `delete`, no `truncate` and no `retention`. ⛔ AND THE OPERATOR ARMS WERE DEAD
    # (round-30 review, P1): a trailing `\b` cannot sit between `>` and a SPACE, so
    # `recorded_at > '2026-06-01'` — the exact shape round 28 measured — missed, and
    # only a no-space form like `ts >now()` matched. The lookahead demands an OPERAND
    # after the operator, and the cap spelling with no `limit` is scanned too.
    for pattern in (r"\bdelete\s+from\b", r"\btruncate\b", r"\bretention\b",
                    r"\bmax_events\b", r"\blimit\b", r"\bfetch\s+first\b",
                    r"\binterval\b", r"\bnow\(\)\s*[-+]",
                    r"\b(?:ts|recorded_at)\s*(?:>=|<=|>|<|between)\s*(?=\S|$)"):
        assert not re.search(pattern, sql), (
            f"the record home must not carry {pattern!r} — a cap or a retention "
            f"window here is a second policy nobody reviews as policy: {sql!r}")
    # ⛔ THE LEXICON WAS THE WHOLE PROBLEM (round-31 review, P2). Every round added
    # spellings to that tuple and the next mutant stepped AROUND the column: `ts::date >`
    # and `date_trunc('day', recorded_at) >` (a cast or a wrapper between column and
    # operator) and `'2026-06-01'::timestamptz < ts` (operand first) all walked through,
    # each a hard-coded retention cut-off baked into the tenancy policy. So the
    # PREDICATES are pinned instead of the words that might express one: every
    # `USING (...)` / `WITH CHECK (...)` body this migration declares must be one of the
    # two ALLOWED tenancy predicates, and a third body — whatever its lexicon — is the
    # error. Belt: the lexicon above still catches a window spelled outside a policy.
    # ⛔ A BLOCK COMMENT BETWEEN THE KEYWORD AND `(` HID THE WHOLE PREDICATE (round-32
    # review, P2): `USING /* tenancy */ (ts::date > '2026-06-01')` contributed no body at
    # all, and a policy with NO predicate clause (`FOR SELECT TO public`) contributed
    # none either — so the count stayed 5 while the table gained an allow-all policy.
    # Block comments are stripped before the scan (by `_strip_sql_comments`, above — the
    # `re.sub(r"/\*.*?\*/")` that used to run HERE was dead: it ran on text the lexer had
    # already stripped, and its non-greedy body could cut ACROSS a literal that merely
    # contained `/*`, which is the one thing that lexer's docstring promises cannot
    # happen; round-2 review of this head, P3). POLICIES are counted
    # independently of their predicates.
    assert len(re.findall(r"\bcreate\s+policy\b", sql)) == 3, (
        "this migration declares a number of policies other than three — re-read every "
        f"one of them as policy: {sql!r}")
    allowed = {"org_id = current_setting('app.current_org_id', true)", "true"}
    bodies: list[str] = []
    for match in re.finditer(r"\b(?:using|with\s+check)\s*\(", sql):
        depth, index = 1, match.end()
        while index < len(sql) and depth:
            depth += {"(": 1, ")": -1}.get(sql[index], 0)
            index += 1
        bodies.append(" ".join(sql[match.end():index - 1].split()))
    assert len(bodies) == 5, (
        f"this migration declares {len(bodies)} policy predicate(s) — pin the count, so "
        f"a NEW policy is re-read as policy and not slipped in: {bodies}")
    assert set(bodies) <= allowed, (
        "a policy predicate other than the tenancy pair is a retention window or a cap "
        f"declared where nobody reviews it as policy: {sorted(set(bodies) - allowed)}")
    # ⛔ A CUT-OFF IS A CUT-OFF WHEREVER IT IS DECLARED (round-32 review, P2): a window
    # spelled as a table CHECK — `CHECK (date_trunc('day', ts) > '2026-06-01')` — is
    # outside every policy and outside the lexicon above, and it refuses rows just the
    # same. The CHECK bodies are allowlisted for the same reason the predicates are.
    allowed_checks = {"seq >= 0", "type <> ''", "event_id <> ''"}
    checks: list[str] = []
    for match in re.finditer(r"(?<!with )\bcheck\s*\(", sql):
        depth, index = 1, match.end()
        while index < len(sql) and depth:
            depth += {"(": 1, ")": -1}.get(sql[index], 0)
            index += 1
        checks.append(" ".join(sql[match.end():index - 1].split()))
    assert set(checks) <= allowed_checks, (
        "a table CHECK that is not one of the three declared invariants — a retention "
        f"cut-off or a cap dressed as a constraint: {sorted(set(checks) - allowed_checks)}")
    # ⛔ …AND POLICIES AND CHECKS ARE NOT THE ONLY PLACES A WINDOW CAN BE DECLARED
    # (round-33 review, P2): a `BEFORE INSERT` trigger that raises for rows below a date
    # floor is a retention rule in every sense, and it is neither a policy predicate nor a
    # CHECK body — the reviewer's `graph_event_floor_trg` (spelled through
    # `date_trunc('day', NEW.ts)`, so outside the lexicon too) passed this test GREEN. The
    # FORM SET is pinned, not just the predicates: this migration declares a table, three
    # policies, an index and a table-level grant — no trigger, no function, no rule, no
    # procedure, and no column DEFAULT that is not one of the two declared ones (`{}`'s
    # cast and `now()`). Anything else is a behaviour of its own and needs re-reading here.
    # ⛔ …AND `CREATE CONSTRAINT TRIGGER` SPELLS A WORD IN BETWEEN (round-34 review, P2):
    # the form scan required `create [or replace] <form>`, so a `CONSTRAINT TRIGGER`
    # (or an `EVENT TRIGGER`, and the same two words inside a `DO $$ … EXECUTE 'CREATE
    # CONSTRAINT TRIGGER …' $$` block, since the scan is text) matched nothing and shipped
    # a deferred floor trigger with this test green (measured) — the exact harm the pin
    # was added for, reachable because trigger FUNCTIONS this repo already holds live in
    # earlier migrations. The qualifier is part of the form.
    forms = re.findall(
        r"\bcreate\s+(?:or\s+replace\s+)?(?:(?:constraint|event)\s+)?"
        r"(trigger|function|rule|procedure)\b", sql)
    assert not forms, (
        "this migration declares executable DDL ("
        f"{sorted(set(forms))}) — a trigger/rule/function is where a retention floor or a "
        "cap goes when it must stay invisible to a policy scan; re-read it and extend this "
        "pin deliberately if it is genuinely needed")
    assert not re.findall(r"\b(?:alter|create)\s+table\b[^;]*?\b(enable|disable)\s+trigger\b",
                          sql), "the migration toggles a trigger"
    defaults = {" ".join(d.split()) for d in re.findall(r"\bdefault\s+([^,\n]+)", sql)}
    assert defaults <= {"'{}'::jsonb", "now()"}, (
        "a column DEFAULT outside the declared pair — a `greatest(now(), '<a date>')` floor "
        f"is a retention rule spelled as a default: {sorted(defaults)}")


# ════════════════════════════════════════════════════════════════════════════
# 6. The serving path is untouched — the graph is still the authority
# ════════════════════════════════════════════════════════════════════════════
def test_read_after_still_reads_the_graph_and_not_the_record():
    """Step 2's contract: MIRROR the writes, keep the READS on the authority.

    A change that moved a read here without step 3's measured cutover would ship
    the silent subscriber gap this whole route is ordered around.
    """
    src = (REPO_ROOT / "tortoise" / "event_store.py").read_text(encoding="utf-8")
    body = src.split("def read_after(", 1)[1].split("\ndef ", 1)[0]
    assert "MATCH (e:GraphEvent)" in body, (
        "read_after is the ONE serving reader and it reads the graph at this head")
    assert "event_record" not in body, (
        "read_after must not reach the record: the cutover is steps 3–5 and it "
        "is gated on a measured census, not on this change")


def test_the_mirror_is_the_only_record_caller_in_the_event_store():
    r"""One boundary, so "does the feed write the record" has one answer.

    ⛔ BOTH SPELLINGS ARE READ (review round 5's note): the outer handler binds the
    module as `_er` (`from . import event_record as _er`) and calls
    `_er.record_refusal(...)`, which an `event_record\.(\w+)\(` scan cannot see — so
    the guard would have missed exactly the third verb it was extended for. The
    alias is part of the pattern now, and `record_refusal` is in the expected set:
    it does not WRITE the record, but it is a boundary call, and a guard that cannot
    see it cannot say "only these".
    """
    src = (REPO_ROOT / "tortoise" / "event_store.py").read_text(encoding="utf-8")
    calls = re.findall(r"\b(?:event_record|_er)\.(\w+)\(", src)
    assert sorted(set(calls)) == ["mirror_armed", "mirror_event", "record_refusal"], calls
    # ⛔ A TEXT SCAN REFUSES SPELLINGS, NOT THE CLASS (round-28/29 review, P2 then P3).
    # Each round closed ONE spelling and the next mutant walked past it:
    # `from .event_record import X` first, then `from tortoise.event_record import X`,
    # then a THIRD alias (`from . import event_record as _rec` — module `.`, so a
    # module-name test cannot see it at all). The question is structural, so it is asked
    # of the AST, and the ALIAS POPULATION is pinned rather than each call site: every
    # name bound to the record module must be one of the two the file declares, and the
    # verbs reached through ANY of them must be exactly the three above. That makes a
    # fourth spelling red before anyone has to think of it.
    tree = ast.parse(src)
    record_verbs = {"mirror_armed", "mirror_event", "record_refusal", "record_rows",
                    "record_span", "compare"}
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = (node.module or "")
            if module.split(".")[-1] == "event_record":
                raise AssertionError(
                    f"event_store binds a record VERB directly at line {node.lineno} "
                    f"({module!r}) — the resulting bare call is invisible to this "
                    "guard; import the module instead (the boundary IS the module)")
            for alias in node.names:
                if alias.name == "event_record":
                    aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[-1] == "event_record":
                    aliases.add(alias.asname or alias.name.split(".")[0])
    assert aliases == {"event_record", "_er"}, (
        f"the record module is bound under unexpected names in event_store: {aliases} "
        "— pin the population, or a fourth spelling walks past the verb scan")
    # ⛔ BINDING THE MODULE OR ITS VERBS TO A NEW NAME IS THE WHOLE HOLE (round-30
    # review, P2). The import-population pin above only sees names bound by `import`:
    # `_rec = event_record` and `rows_of = _er.record_rows` each reach a fourth verb
    # with the guard green (both measured). The rule is therefore stated as a
    # PROHIBITION on rebinding, not as an enumeration of the bindings we thought of:
    # nothing may take the module or one of its attributes into a local name, because
    # that is what makes the attribute scan blind.
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign)
                or (isinstance(node, ast.AnnAssign) and node.value is not None)
                or isinstance(node, ast.NamedExpr)):
            continue
        value = node.value
        values = value.elts if isinstance(value, (ast.Tuple, ast.List)) else [value]
        for bound in values:
            if isinstance(bound, ast.Name) and bound.id in aliases:
                raise AssertionError(
                    f"event_store rebinds the record module to another name at line "
                    f"{node.lineno} — a local alias escapes this guard's verb scan; "
                    "use one of the two declared module names")
            if (isinstance(bound, ast.Attribute) and isinstance(bound.value, ast.Name)
                    and bound.value.id in aliases):
                raise AssertionError(
                    f"event_store takes {bound.attr!r} off the record module into a "
                    f"local name at line {node.lineno} — a verb handle bypasses the "
                    "attribute scan this guard is built on")
    # ⛔ A HANDLE IS A HANDLE WHATEVER SYNTACTIC SHAPE CARRIES IT (round-31 review, P3).
    # Walking assignment FORMS missed `{"rows": _er.record_rows}` called through its
    # key, `map(event_record.record_rows, …)`, `key=_er.record_span`, `partial(...)` and
    # `getattr(_er, "record_rows")` — all measured green with the three legitimate calls
    # untouched. So the rule is stated on the ATTRIBUTE ITSELF: a record verb may be
    # referenced ONLY as the `func` of a call on the module. Any other position is the
    # error, which closes every carrier at once instead of one statement shape per round.
    sanctioned = {
        id(node.func) for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in aliases
        and node.func.attr in record_verbs
    }
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id in aliases and node.attr in record_verbs
                and id(node) not in sanctioned):
            raise AssertionError(
                f"event_store references {node.value.id}.{node.attr} at line "
                f"{node.lineno} in a position other than a direct call — a stored, "
                "passed or keyed verb handle bypasses the attribute scan, and the "
                "boundary is those three CALLS")
        # ⛔ …AND A CARRIER WITH NO `ast.Attribute` AT ALL (round-32 review, P3): the
        # rule above cannot see `getattr(_er, "record_rows")`, `vars(_er)[…]` or
        # `_er.__dict__["record_rows"]`, because the verb is a STRING there. Those are
        # the same handle by another spelling, so they are refused by name.
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in {"getattr", "vars"} and node.args):
            first = node.args[0]
            if isinstance(first, ast.Name) and first.id in aliases:
                raise AssertionError(
                    f"event_store reaches a record verb by NAME at line {node.lineno} "
                    f"({node.func.id}({first.id}, …)) — a string-keyed verb bypasses "
                    "every attribute rule here; call it on the module directly")
        if (isinstance(node, ast.Attribute) and node.attr == "__dict__"
                and isinstance(node.value, ast.Name) and node.value.id in aliases):
            raise AssertionError(
                f"event_store indexes the record module's __dict__ at line "
                f"{node.lineno} — that is the verb table by another name")
        # ⛔ …AND A MODULE THE FILE FETCHES BY STRING IS A MODULE THE ALIAS POPULATION
        # NEVER SAW (round-33 review, P3). Every rule above starts from a NAME bound to
        # the record module, so `importlib.import_module("tortoise.event_record")
        # .record_rows(…)` — the same lazy-import idiom `_mirror_append` itself uses to
        # dodge the cycle — produced no import node, no alias and an `Attribute` whose
        # value is a `Call`, and the whole guard read GREEN (measured). The verb is a
        # STRING here, so the string is what is refused: importing the record module
        # dynamically, or naming a record verb in a string that is going to a getter.
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if text.split(".")[-1] == "event_record" or text in record_verbs:
                raise AssertionError(
                    f"event_store spells {text!r} as a STRING at line {node.lineno} — a "
                    "dynamically imported module or a name-keyed verb bypasses the alias "
                    "population entirely; import the module and call it directly")
        if (isinstance(node, ast.Attribute) and node.attr in {"attrgetter", "methodcaller",
                                                             "__getattribute__"}):
            raise AssertionError(
                f"event_store uses {node.attr} at line {node.lineno} — a verb reached "
                "through a getter is a stored handle by another spelling")
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in {"__import__", "import_module", "attrgetter",
                                     "methodcaller"}):
            raise AssertionError(
                f"event_store calls {node.func.id}() at line {node.lineno} — dynamic "
                "import is how the record module arrives without an import node")
    by_alias: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in aliases):
            by_alias.setdefault(node.func.value.id, set()).add(node.func.attr)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in record_verbs):
            raise AssertionError(
                f"event_store calls {node.func.id}() by BARE NAME at line {node.lineno} "
                "— a bound verb bypasses the attribute scan this guard is built on")
    reached = set().union(*by_alias.values()) if by_alias else set()
    assert reached == {"mirror_armed", "mirror_event", "record_refusal"}, (
        f"the record module is reached through {reached}, under {by_alias} — the "
        "boundary is those three verbs and nothing else")


# ════════════════════════════════════════════════════════════════════════════
# 7. LIVE legs — the record, on a real Postgres (TEST_RECORD_DB_URI)
# ════════════════════════════════════════════════════════════════════════════
pytest_live = pytest.mark.skipif(
    not HAS_RECORD_DB,
    reason="TEST_RECORD_DB_URI not set — no Postgres carrying the record migrations")


@pytest.fixture()
def record_tenant():
    """A tenant pair no other test in this process has used, plus its schema."""
    from tests.test_9078_record_written_by_production_path import _ensure_record_schema, _record_db

    conn = _record_db()
    _ensure_record_schema(conn)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:10]}"
    org, graph = f"org-13094-{token}", f"graph-13094-{token}"
    with conn.cursor() as cur:
        cur.execute("INSERT INTO public.organizations (id, name) VALUES (%s, %s)",
                    (org, org))
        cur.execute("INSERT INTO public.graphs (id, org_id, name) VALUES (%s, %s, %s)",
                    (graph, org, graph))
        cur.execute("SELECT to_regclass('public.graph_event')")
        assert cur.fetchone()[0] is not None, (
            "the migration did not create public.graph_event")
    try:
        yield conn, (org, graph)
    finally:
        conn.close()


@pytest.fixture()
def reader(record_tenant):
    """The record's READ door's own shape: the APP ROLE, inside a transaction.

    ⛔ Two requirements, both `scope_connection`'s and both deliberate: a
    SUPERUSER/BYPASSRLS connection is refused (it evaluates no tenancy predicate
    at all), and an AUTOCOMMIT connection is refused (a transaction-local
    `set_config` is discarded the moment its statement ends, so the policy would
    read an empty GUC and deny the row — measured, `''` against the tenant the
    caller set). Production reads through `record_serve.open_record`, which is
    exactly this shape.
    """
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.test_9078_record_written_by_production_path import _app_role_dsn

    conn = psycopg2.connect(_app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
    conn.autocommit = False
    try:
        yield conn
    finally:
        if not conn.closed:
            with __import__("contextlib").suppress(Exception):
                conn.rollback()
            conn.close()


@pytest_live
def test_a_live_mirror_row_round_trips_field_for_field(monkeypatch, record_tenant,
                                                        reader):
    """The end-to-end shape: one emit, one record row, identical fields.

    Run as the record's APP ROLE, because `scope_connection` refuses a
    superuser/owner connection — the same gate production passes through.
    """
    from tests.test_9078_record_written_by_production_path import _app_role_dsn

    _conn, (org, graph) = record_tenant
    dsn = os.environ["TEST_RECORD_DB_URI"]
    monkeypatch.setenv(er.MIRROR_ENV, "1")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(dsn))
    from tortoise import record_writer as rw

    monkeypatch.setenv(rw.RECORD_SINGLE_TENANT_ENV, "1")
    monkeypatch.setenv(rw.RECORD_ORG_ENV, org)
    monkeypatch.setenv(rw.RECORD_GRAPH_ENV, graph)

    payload = {"id": "p-live", "content": "the mirror writes a row"}
    outcome = er.mirror_event(1, "PointAdded", "ev-live-1", payload,
                              ts="2026-12-01T00:00:00+00:00")
    assert outcome.status == er.MIRRORED, outcome.detail

    rows = er.record_rows(reader, org_id=org, graph_id=graph)
    assert len(rows) == 1
    row = rows[0]
    assert row["seq"] == 1
    assert row["type"] == "PointAdded"
    assert row["event_id"] == "ev-live-1"
    assert row["payload"] == payload, "the payload is the graph's own dict, parsed"
    assert row["ts"] == "2026-12-01T00:00:00+00:00", (
        f"the record door must hand back the feed's ISO-8601 string, not a "
        f"datetime — {row['ts']!r}")
    # The reader really is the record's boundary role — otherwise
    # `scope_connection` would have refused, and this leg would be proving the
    # read door against a connection production never uses.
    with reader.cursor() as cur:
        cur.execute("SELECT current_user")
        assert cur.fetchone()[0] == "tortoise_record_app"


@pytest_live
def test_a_live_retried_event_id_writes_one_row(monkeypatch, record_tenant, reader):
    _conn, (org, graph) = record_tenant
    from tests.test_9078_record_written_by_production_path import _app_role_dsn

    monkeypatch.setenv(er.MIRROR_ENV, "1")
    monkeypatch.setenv("TORTOISE_RECORD_DSN",
                       _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
    from tortoise import record_writer as rw

    monkeypatch.setenv(rw.RECORD_SINGLE_TENANT_ENV, "1")
    monkeypatch.setenv(rw.RECORD_ORG_ENV, org)
    monkeypatch.setenv(rw.RECORD_GRAPH_ENV, graph)

    first = er.mirror_event(1, "PointAdded", "ev-dup", {"a": 1},
                            ts="2026-12-01T00:00:00+00:00")
    again = er.mirror_event(1, "PointAdded", "ev-dup", {"a": 1},
                            ts="2026-12-01T00:00:00+00:00")
    assert first.status == er.MIRRORED
    assert again.status == er.DUPLICATE
    span = er.record_span(reader, org_id=org, graph_id=graph)
    assert span["count"] == 1 and span["max_seq"] == 1
    assert span["by_type"] == {"PointAdded": 1}


@pytest_live
def test_a_live_tenant_is_covered_by_its_census_and_short_when_a_row_is_missing(
        monkeypatch, record_tenant, reader):
    """The census on real rows: `covered`, then `short` once one row is gone."""
    conn, (org, graph) = record_tenant
    from tests.test_9078_record_written_by_production_path import _app_role_dsn

    monkeypatch.setenv(er.MIRROR_ENV, "1")
    monkeypatch.setenv("TORTOISE_RECORD_DSN",
                       _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
    from tortoise import record_writer as rw

    monkeypatch.setenv(rw.RECORD_SINGLE_TENANT_ENV, "1")
    monkeypatch.setenv(rw.RECORD_ORG_ENV, org)
    monkeypatch.setenv(rw.RECORD_GRAPH_ENV, graph)

    graph_rows = []
    for i in (1, 2, 3):
        graph_rows.append({"seq": i, "event_id": f"ev-{i}", "type": "PointAdded",
                           "ts": "2026-12-01T00:00:00+00:00", "payload": {"n": i}})
        outcome = er.mirror_event(i, "PointAdded", f"ev-{i}", {"n": i},
                                  ts="2026-12-01T00:00:00+00:00")
        assert outcome.status == er.MIRRORED, outcome.detail

    recorded = er.record_rows(reader, org_id=org, graph_id=graph)
    assert er.compare(graph_rows, recorded)["verdict"] == er.COVERED

    with conn.cursor() as cur:
        cur.execute("DELETE FROM public.graph_event WHERE org_id = %s AND graph_id = %s "
                    "AND event_id = %s", (org, graph, "ev-2"))
    recorded = er.record_rows(reader, org_id=org, graph_id=graph)
    verdict = er.compare(graph_rows, recorded)
    assert verdict["verdict"] == er.SHORT
    assert verdict["graph_rows"] == 3 and verdict["record_rows"] == 2


@pytest_live
def test_a_live_payload_only_emit_reaches_the_record_where_the_journal_does_not(
        monkeypatch, record_tenant):
    """Refutation 1, on the record's own home: the row exists with NO journal row.

    This is WHY the home is not `journal_event`: `PointRetracted` is emitted with
    a payload and no point/id/turns, so `_emit_event` writes the store and no
    JSONL record. The record home must therefore hold a row the journal never
    sees — and it does.
    """
    conn, (org, graph) = record_tenant
    from tests.test_9078_record_written_by_production_path import _app_role_dsn

    monkeypatch.setenv(er.MIRROR_ENV, "1")
    monkeypatch.setenv("TORTOISE_RECORD_DSN",
                       _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
    from tortoise import record_writer as rw

    monkeypatch.setenv(rw.RECORD_SINGLE_TENANT_ENV, "1")
    monkeypatch.setenv(rw.RECORD_ORG_ENV, org)
    monkeypatch.setenv(rw.RECORD_GRAPH_ENV, graph)

    outcome = er.mirror_event(1, "PointRetracted", "ev-payload-only",
                              {"id": "p-retracted"}, ts="2026-12-01T00:00:00+00:00")
    assert outcome.status == er.MIRRORED, outcome.detail
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM public.graph_event WHERE org_id = %s "
                    "AND graph_id = %s", (org, graph))
        assert cur.fetchone()[0] == 1
        cur.execute("SELECT count(*) FROM public.journal_event WHERE org_id = %s "
                    "AND graph_id = %s", (org, graph))
        assert cur.fetchone()[0] == 0, (
            "the journal is empty for this tenant — which is exactly why "
            "journal_event could not be the feed's home")
