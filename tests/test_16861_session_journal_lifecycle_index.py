"""#16861 — Session journal probes hit LEAKPROOF partial indexes under RLS.

`public.journal_event` has RLS enabled and `tortoise_record_app` is
NOBYPASSRLS, so only LEAKPROOF predicates can be pushed ahead of the security
barrier into an index. The Session lifecycle probes used by
`_session_allow_new_sql` / `_session_replay_ok_sql` must therefore:

1. be backed by partial indexes on LEAKPROOF columns only, predicated on the
   literal `event_type IN ('SessionRecorded', 'SessionDeleted')` pair; and
2. spell that literal IN list in every journal_event probe (a bound
   `event_type = %s` cannot prove a partial predicate), and compare a known
   `recorded_at` directly instead of wrapping it in `(%s IS NULL OR ...)` so it
   enters the Index Cond.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tortoise import record_projection as rp
from tortoise.source_identity import session_edit_identity

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = "20261219000000_record_journal_session_lifecycle_index.sql"
EVENT_TYPES_IN = "event_type IN ('SessionRecorded', 'SessionDeleted')"
INDEXES = (
    (
        "idx_journal_event_session_lifecycle",
        "(org_id, graph_id, event_type, recorded_at, seq)",
    ),
    (
        "idx_journal_event_session_lifecycle_seq",
        "(org_id, graph_id, seq)",
    ),
)

_CASES = (
    # (record, position, dated)
    # Unpositioned: anonymous undated, anonymous dated, identified undated, identified dated
    ({"type": "SessionRecorded", "id": "s1", "turn_count": 1}, None, False),
    ({"type": "SessionDeleted", "id": "s1"}, None, False),
    ({"type": "SessionRecorded", "id": "s1", "ts": "2026-12-14T00:00:00Z"}, None, True),
    ({"type": "SessionRecorded", "id": "s1", "event_id": "e1"}, None, False),
    ({"type": "SessionRecorded", "id": "s1", "ts": "2026-12-14T00:00:00Z",
      "event_id": "e1"}, None, True),
    # Numbered: anonymous undated, anonymous dated, identified undated, identified dated
    ({"type": "SessionRecorded", "id": "s1", "turn_count": 1}, 1, False),
    ({"type": "SessionDeleted", "id": "s1"}, 1, False),
    ({"type": "SessionRecorded", "id": "s1", "ts": "2026-12-14T00:00:00Z"}, 1, True),
    ({"type": "SessionRecorded", "id": "s1", "event_id": "e1"}, 1, False),
    ({"type": "SessionRecorded", "id": "s1", "ts": "2026-12-14T00:00:00Z",
      "event_id": "e1"}, 1, True),
)


def test_migration_adds_leakproof_partial_session_indexes():
    assert MIGRATION in rp.RECORD_MIGRATIONS
    sql = (ROOT / "supabase" / "migrations" / MIGRATION).read_text(encoding="utf-8")
    sql = re.sub(r"--[^\n]*", "", sql)
    for name, columns in INDEXES:
        match = re.search(
            rf"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+{name}\b(.*?);",
            sql,
            re.S | re.I,
        )
        assert match, f"missing partial index {name}"
        definition = re.sub(r"\s+", " ", match.group(1)).strip()
        assert f"ON public.journal_event {columns}" in definition, definition
        assert EVENT_TYPES_IN in definition, definition
        # An index key or predicate touching jsonb is non-LEAKPROOF and
        # unreachable under tortoise_record_app's RLS barrier.
        assert "payload" not in definition and "->" not in definition, definition


@pytest.mark.parametrize(("record", "position", "dated"), _CASES)
def test_session_journal_probes_carry_the_partial_index_predicate(
    record, position, dated,
):
    identity = session_edit_identity(record)
    allow = rp._session_allow_new_sql(
        "o", "g", record, "s1", identity.digest, position,
    )
    probes = [("allow", allow)]
    if isinstance(position, int):
        probes.append(("replay", rp._session_replay_ok_sql(
            "o", "g", "s1", position, identity.instant,
            positional_only=(identity.instant is None
                             and not bool(record.get("event_id"))),
        )))
    direct = "j.recorded_at = %s::timestamp AT TIME ZONE 'UTC'"
    for kind, expr in probes:
        assert "::timestamp IS NULL" not in expr.sql, expr.sql
        assert expr.sql.count("public.journal_event") == expr.sql.count(EVENT_TYPES_IN), (
            "every journal_event probe must carry the literal partial-index "
            f"predicate {EVENT_TYPES_IN}: {expr.sql}"
        )
        assert len(re.findall(r"%s", expr.sql)) == len(expr.params)
        if kind == "allow":
            assert (direct in expr.sql) is dated
            if isinstance(position, int):
                assert ("k.recorded_at = j.recorded_at" in expr.sql) is dated
        else:
            assert ("k.recorded_at = j.recorded_at" in expr.sql) is dated


@pytest.mark.parametrize(("record", "position", "dated"), _CASES)
def test_session_binding_uses_exact_digest_unless_anonymous_undated(
    record, position, dated,
):
    """#17162: keep the third index key usable when an alias cannot match."""
    digest = session_edit_identity(record).digest
    allow = rp._session_allow_new_sql("o", "g", record, "s1", digest, position)
    alias = not dated and not record.get("event_id")
    assert ("substr(b.digest, 1, 65)" in allow.sql) is alias
    if not alias:
        assert "AND b.digest = %s" in allow.sql

    # The next argument after the digest(s) belongs to the edit-key exclusion
    # for numbered deliveries and the journal tenant for unpositioned ones.
    start = allow.sql.index("b.digest = %s")
    offset = allow.sql[:start].count("%s")
    expected = (digest, digest) if alias else (digest,)
    following = f"seq:{position}" if position is not None else "o"
    assert allow.params[offset:offset + len(expected) + 1] == (*expected, following)
