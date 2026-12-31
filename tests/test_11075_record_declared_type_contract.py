"""The record write path's DECLARED-TYPE contract (#11075, epic #7879).

WHAT THIS PINS. A column's declared type has refused its producer's value
**twice**, and both times the row was DROPPED while the journal stayed intact
and `/health` read `ok: true`:

| incident | column | declared | emitted | how it surfaced |
|---|---|---|---|---|
| #9264 | `session.capture_redactions` | `jsonb` | an integer | same day |
| #10593 | `point.search_keys` | `jsonb` | the graph's flat space-joined **string** | ~2 days, `write_failed` climbing |

Neither was visible to any existing pin: the journal carried the field, the
projection placed it, replay was idempotent — every per-seam assertion passed.
The value was simply unacceptable to the column, which is a property no
per-seam assertion covers. This file asks that property directly:

    for every column the writer BINDS a Python value to:
        declared type read from the MIGRATIONS  accepts  that value

WHAT "ACCEPTS" MEANS, AND WHY IT IS NOT A TYPE TABLE OF CONVENIENCE. The value
compared is the value the statement actually carries — i.e. AFTER the writer's
own `_jsonb_or_scalar` encoding — and the predicate models what the DRIVER
sends, because that is what Postgres refuses on:

  * a Python `int`/`bool`/`float` is sent with its own type OID, so a `jsonb`
    column refuses it (`42804 DatatypeMismatch`) — this is #9264's mechanism;
  * a Python `str` is sent as `text`, and `text → jsonb` is an ASSIGNMENT CAST
    that PARSES the text, so a non-JSON string is refused (`22P02`) — this is
    #10593's mechanism. `_jsonb_or_scalar` now JSON-quotes a string bound to a
    `jsonb` column (#9548), so that arm is closed AT THE WRITER; the pin models
    the encoded value, not the raw one, or it would certify a failure that can
    no longer happen and red on a correct tree.

⚠️ THE ISSUE'S OWN RED-ARM INDICATOR IS STALE AT THIS HEAD, AND THIS FILE SAYS
SO RATHER THAN SATISFYING IT LITERALLY. #11075 asks for a test that goes RED on
a reverted `20261102000002_record_point_search_keys_text.sql` (column back to
`jsonb`, producer still emitting a string). Since #11128/#9548 the writer
JSON-quotes that string, so the reverted column would ACCEPT it and no row would
be dropped: a pin that reddened there today would be red on a tree that is
CORRECT, and its obvious "repair" — exempt the column, or revert the narrowing —
is the outage this pin exists to prevent. The discriminating arm is therefore
the one that is still live: a NON-STRING scalar bound to `jsonb` (the #9264
shape), which `_jsonb_or_scalar` passes through unencoded. Both arms are
asserted below, each for the reason that actually holds.

WHY A DERIVED CHECK AND NOT A HAND-KEPT VOCABULARY. `tests/test_9078_record_
written_by_production_path.py` used to hold `_SCHEMA_DISAGREEMENTS`, an
explicit column→error map, and it was made "gone rather than parked" once its
last entry closed (#10717 narrowed `search_keys`). That removal was right for a
hand-kept vocabulary that outlives its defect. This check is a different kind of
object: it is CLOSED OVER THE MIGRATION SET — `test_the_enumeration_accounts_
for_every_declared_column` reds on any column of any record table that is in no
named set — so it cannot go empty, cannot outlive its subject, and cannot be
satisfied by deleting its last entry. That distinction is the reason this one is
not a re-add of a removed decision.

DB-FREE. The declared types come from `supabase/migrations/`, the values from
`replay_plan` over the registry's producer-shaped corpus. No connection, no
graph, no extra dependency — so it rides `TORTOISE_TEST_CARVE_OUT=1`.

⚠️ WHAT THIS PIN COULD NOT SEE AT ITS FIRST HEAD, AND THE TWO ARMS THAT CLOSE IT
(#11075, measured). A pin is only as discriminating as the SHAPES in its
population, and two of them were missing:

  * `point.search_keys` was judged only as the already-flattened STRING. The
    record boundary's flatten rule (`record_projection._record_column_value`)
    is skipped for a `str`, so deleting it left this file 11/11 GREEN while a
    raw snapshot's ARRAY reached the `text` column as `_jsonb_or_scalar`'s JSON
    text — accepted, so no refusal: the #10620 second-representation class, a
    row written with the WRONG VALUE. Closed by
    `test_the_RAW_array_form_of_search_keys_is_bound_as_the_flat_string`, which
    replays the raw array and asserts the bound value IS the graph's flat form.
  * `session_narrative.capture_redactions` was exempted as "not bound by a
    Python value", because the corpus spelled the count `captureRedactions`
    (camelCase, which binds `public.session` only). The producer's own spelling
    is `capture_redactions` (`sdk._emit_event("SessionRecorded",
    capture_redactions=redacted_total)`), and it binds BOTH columns — so a
    narrative column of a type that cannot hold the count dropped every
    narrative row with this file 11/11 GREEN. Closed by the snake_case corpus
    record plus `test_the_narrative_arm_reds_when_its_column_cannot_hold_the_
    count`, and by removing that false exemption.

Both arms are the same rule: judge the value the WRITER BINDS for the shape a
PRODUCER actually emits, and assert the consequence (the refused type, or the
wrong stored value) rather than an incidental shape.

READING OF THE WRITER: `replay_plan` emits `Statement(sql, params)`; `columns`
is deliberately `None` whenever a `_SqlExpr` shifts the pairing (#10620), so the
enumeration below pairs columns to parameters from the STATEMENT TEXT (four
shapes: `INSERT … VALUES`, `INSERT … SELECT`, `UPDATE … SET`, and a `DELETE`,
which writes no column and is skipped). That is a mechanical derivation — no
column list is restated anywhere in this file.
"""
from __future__ import annotations

import json
import math
import re
import shutil
from pathlib import Path
from typing import Any

from tests.test_record_projection import _everything_records
from tortoise import record_projection as rp

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = REPO_ROOT / "supabase" / "migrations"

#: The migrations whose UP direction NARROWS a column out of `jsonb`. Named here
#: only to be REMOVED from a copy of the tree (the mutation arms below); nothing
#: in the assertions reads them.
NARROWING_MIGRATIONS = (
    "20261022000001_record_session_capture_redactions_integer.sql",
    "20261102000002_record_point_search_keys_text.sql",
)


# ════════════════════════════════════════════════════════════════════════════
# 1. The enumeration — statement text → (table, column, bound value)
# ════════════════════════════════════════════════════════════════════════════


def _split_top_level(text: str) -> list[str]:
    """`text` split on commas that are not inside parentheses or a literal."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quoted = False
    for char in text:
        if char == "'":
            quoted = not quoted
        if not quoted:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif char == "," and depth == 0:
                parts.append("".join(current))
                current = []
                continue
        current.append(char)
    if current:
        parts.append("".join(current))
    return [part.strip() for part in parts]


def _matching_paren(text: str, start: int) -> int:
    """Index of the `)` matching `text[start] == "("` (quote-aware), else -1."""
    depth = 0
    quoted = False
    for index in range(start, len(text)):
        char = text[index]
        if char == "'":
            quoted = not quoted
        elif not quoted:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    return index
    return -1


_INSERT_RE = re.compile(r"INSERT INTO\s+public\.(\w+)\s*\(")
_UPDATE_RE = re.compile(r"UPDATE\s+public\.(\w+)\s+SET\s+")
_UPDATE_WHERE_RE = re.compile(r"\sWHERE\s")
_VALUES_RE = re.compile(r"\bVALUES\s*\(")
_SELECT_RE = re.compile(r"\bSELECT\s+")
_SELECT_FROM_RE = re.compile(r"\s+FROM\s+")
_SET_ITEM_RE = re.compile(r'\s*"?(\w+)"?\s*=\s*(.*)$', re.S)
_PLAIN_PARAM = ("%s", "%s::jsonb")
#: A single parameter the writer CASTS (`COALESCE(%s::timestamptz, now())`,
#: `%s::jsonb`). A Python value IS bound there -- the cast only changes how
#: Postgres parses it -- so it is judged against the DECLARED column type rather
#: than filed as a database expression. `journal_event.recorded_at` is the case
#: that matters: it carries the producer's raw `ts`, and a `ts` Postgres cannot
#: parse refuses the WHOLE statement (#11075 review P2).
_CAST_PARAM_RE = re.compile(
    r"^(?:COALESCE\(\s*)?%s::[a-z][a-z ]*(?:with time zone|without time zone)?",
    re.I,
)


def _binds_a_python_value(item: str) -> bool:
    """Does `item` bind exactly one Python value to its column?"""
    text = item.strip()
    return text in _PLAIN_PARAM or bool(_CAST_PARAM_RE.match(text))


def _bindings(sql: str) -> list[tuple[str, str, str]]:
    """`[(table, column, values_item)]` for one statement, in parameter order.

    A `values_item` is either a bare placeholder (`%s`) — a Python value is bound
    to that column — or an SQL EXPRESSION, in which case the database computes
    the value and no Python value is judged. `DELETE` statements write no
    column at all and yield nothing.
    """
    insert = _INSERT_RE.search(sql)
    if insert:
        table = insert.group(1)
        open_paren = insert.end() - 1
        close_paren = _matching_paren(sql, open_paren)
        columns = [c.strip().strip('"')
                   for c in sql[open_paren + 1:close_paren].split(",")]
        values = _VALUES_RE.search(sql, close_paren)
        if values:
            start = values.end() - 1
            items = _split_top_level(sql[start + 1:_matching_paren(sql, start)])
        else:
            select = _SELECT_RE.search(sql, close_paren)
            if select is None:
                return []
            until = _SELECT_FROM_RE.search(sql, select.end())
            items = _split_top_level(
                sql[select.end():until.start()] if until else sql[select.end():])
        if len(items) != len(columns):
            return []
        return [(table, column, item)
                for column, item in zip(columns, items, strict=True)]

    update = _UPDATE_RE.search(sql)
    if update:
        table = update.group(1)
        where = _UPDATE_WHERE_RE.search(sql, update.end())
        assigns = sql[update.end():where.start() if where else len(sql)]
        found = []
        for item in _split_top_level(assigns):
            match = _SET_ITEM_RE.match(item)
            if match:
                found.append((table, match.group(1), match.group(2)))
        return found
    return []


_TABLE_IN_STATEMENT_RE = re.compile(
    r"(?:INSERT INTO|UPDATE|DELETE FROM)\s+public\.(\w+)")


def _table_of(sql: str) -> str:
    found = _TABLE_IN_STATEMENT_RE.search(sql)
    assert found is not None, f"statement names no record table: {sql[:80]!r}"
    return found.group(1)


def _cross_check(statement: Any, authoritative: tuple[str, ...]) -> None:
    """The TEXT-derived columns must agree with the writer's own attribution.

    Both derivations exist on purpose (the writer declines to attribute a
    statement whose `_SqlExpr` shifts the pairing), and two derivations of the
    same fact are exactly how a mis-paired column gets reported on a failure
    line. Where both are available they are compared, so a drift reds here
    instead of silently mis-naming a column.
    """
    binds = _bindings(statement.sql)
    if any(not _binds_a_python_value(item) for _t, _c, item in binds):
        # A `_SqlExpr` item carries the expression's own parameters, so the
        # writer names the SAME column once per parameter (the #9956 key
        # resolution binds `node_key` seven times) while the text derivation
        # names each column once. There is no positional comparison to make;
        # this is the case the writer's attribution exists for.
        return
    derived = [column for _table, column, item in binds
               if _binds_a_python_value(item)]
    stated = [name for name in authoritative if name]
    common = min(len(derived), len(stated))
    assert derived[:common] == stated[:common], (
        "the SQL-text column derivation disagrees with the writer's own "
        f"`param_columns` for {statement.sql[:80]!r}:\n"
        f"  derived: {derived}\n  stated : {stated}"
    )


#: The producer's RAW `search_keys` shape: an ARRAY. `sparse.py` states the
#: contract in words — *"writes `search_keys` as a flat space-joined STRING …
#: raw graph values may still be arrays"* — and #10620 put the flatten rule AT
#: THE RECORD BOUNDARY (`record_projection._record_column_value`) precisely
#: because a raw snapshot can hand the column a list. The elements are prose
#: tokens, not a JSON-looking string, so a mutant that stores the LIST instead of
#: its flat form is distinguishable from the value the graph holds.
RAW_SEARCH_KEYS: tuple[str, ...] = ("err4032", "release", "gate")

#: The record that carries that raw shape. Named (not inlined) because the
#: discriminating arm below replays THIS record on its own.
RAW_SEARCH_KEYS_RECORD: dict[str, Any] = {
    "type": "PointAdded", "ts": "2026-11-06T00:00:00Z", "id": "p-11075-raw",
    "point": {"id": "p-11075-raw", "content": "c",
              "searchKeys": list(RAW_SEARCH_KEYS)},
}


def _corpus() -> list[dict[str, Any]]:
    """The registry's one-record-per-type payloads, plus the incident shapes.

    `_everything_records()` is the corpus that pins TOTALITY over the declared
    record types, reused here so this pin cannot drift to a hand-made fixture
    set. It is the MINIMAL payload per type, though, so it carries neither of
    the two columns whose disagreement with the schema dropped 302 rows. The
    records added below are the PRODUCERS' own shapes, not invented values:

      * `SessionRecorded.capture_redactions` — the capture receipt's count, an
        integer (#9264's emitted value). ⚠️ The SPELLING is part of the fixture:
        `sdk._emit_event("SessionRecorded", capture_redactions=redacted_total)`
        is snake_case, and that is what binds BOTH columns the record reaches —
        `public.session.capture_redactions` and `public.session_narrative.
        capture_redactions`. A camelCase `captureRedactions` binds the `session`
        column ONLY (measured), so a corpus written that way leaves the
        narrative column outside the pin entirely — which is exactly the hole
        that made a `boolean` narrative column invisible (#11075).
      * `PointAdded.point.searchKeys`, TWICE — once as the flat space-joined
        string (`projection/entities.py::flatten_search_keys_prop` is the only
        flattener, #10593's emitted value), and once as the RAW ARRAY a raw
        graph value can still carry. The array shape is what the boundary
        flatten rule governs; a corpus carrying only the flattened string
        cannot see that rule go away, so the pin would certify a stored
        `["err4032", …]` JSON text (#11075).

    A fixture that cannot be produced pins nothing; these can.
    """
    # ⚠️ `ts` is REWRITTEN on every record: `journal_event.recorded_at` is bound
    # from `record["ts"]` (through `%s::timestamptz`), so the registry corpus's
    # placeholder `"T"` is a value Postgres REFUSES — a fixture lie the pin
    # would otherwise carry green (#11075 review P2).
    stamp = "2026-11-06T00:00:00Z"
    records = [{**record, "ts": stamp} for record in _everything_records()]
    return [*records,
        # #15783 / #16191: the minimal object and event carry unrecognised
        # kinds. Known kinds also bind the two SKOS concept ID columns.
        {"type": "ObjectRegistered", "ts": stamp, "id": "o-11075",
         "name": "Roadmap", "objectKind": "core:Project"},
        {"type": "EventRecorded", "ts": stamp, "id": "e-11075",
         "eventId": "e-11075", "eventKind": "meeting"},
        {"type": "SessionRecorded", "ts": stamp, "id": "sess-11075",
         "turn_count": 2, "is_episodic": True, "capture_redactions": 3},
        {"type": "PointAdded", "ts": stamp, "id": "p-11075",
         "point": {"id": "p-11075", "content": "c",
                   "searchKeys": "alpha beta gamma"}},
        # A FRESH nested dict per call: `_corpus()` is re-entered by every
        # `_enumeration()` (i.e. by every `_mismatches()`), so handing out the
        # module-level record's own `point` dict would let any in-place
        # normalisation in the writer rewrite the shape a later arm judges,
        # order-dependently (#11075 review).
        {**RAW_SEARCH_KEYS_RECORD, "ts": stamp,
         "point": {**RAW_SEARCH_KEYS_RECORD["point"],
                   "searchKeys": list(RAW_SEARCH_KEYS)}},
        # #9710: the capture stub-completion discriminator — a producer payload
        # key (`sdk._materialize_session_source` emits `_stub_completion=True`)
        # that the record now stores on the record-only
        # `source.stub_completion` column so the cache's per-label ON CREATE
        # rule can decide the creator-only defaults from the row.
        {"type": "SourceCreated", "ts": stamp, "id": "src-11075",
         "url": "session:s-11075", "sourceKind": "agentSession",
         "_stub_completion": True},
    ]


def _enumeration() -> tuple[list[tuple[str, str, Any]], list[tuple[str, str]]]:
    """`([(table, column, bound_value)], [(table, column)])` over the corpus.

    The first list is what the pin JUDGES; the second is the columns the writer
    fills from a database expression, which no Python value can be judged
    against.
    """
    judged: list[tuple[str, str, Any]] = []
    expressions: list[tuple[str, str]] = []
    for statement in rp.replay_plan(_corpus(), org_id="o", graph_id="g"):
        params = list(statement.params)
        authoritative = statement.param_columns
        if authoritative:
            # The WRITER's own attribution (`Statement.param_columns`, one entry
            # per parameter, `""` for a non-column parameter) — the source of
            # truth, pinned by `test_9548_…::test_every_statement_s_param_columns
            # _align_with_its_params`. The text derivation below is what covers
            # the builders that decline to state it (`_SqlExpr`, INSERT … SELECT,
            # the journal row), and the two are CROSS-CHECKED at the end of this
            # loop so neither can drift alone (#11075 review P3).
            for index, name in enumerate(authoritative):
                if not name or index >= len(params):
                    continue
                judged.append((_table_of(statement.sql), name, params[index]))
            _cross_check(statement, authoritative)
            continue
        offset = 0
        binds = _bindings(statement.sql)
        for table, column, item in binds:
            wanted = item.count("%s")
            chunk = params[offset:offset + wanted]
            offset += wanted
            if _binds_a_python_value(item):
                judged.append((table, column, chunk[0]))
            else:
                expressions.append((table, column))
        # A `VALUES` list is exactly the parameter sequence; an `INSERT … SELECT`
        # adds its subqueries' predicates AFTER it, and an `UPDATE` after its
        # `SET` list — both are checked for a PREFIX match, not equality.
        values_form = _VALUES_RE.search(statement.sql) is not None
        if binds and values_form and offset != len(params):
            raise AssertionError(
                f"the enumeration consumed {offset} of {len(params)} parameters "
                f"for {statement.sql[:90]!r} — the pairing is not exact, so a "
                "mismatch would be reported against the WRONG column"
            )
    return judged, expressions


# ════════════════════════════════════════════════════════════════════════════
# 2. What the declared type accepts — the driver's own behaviour, not a guess
# ════════════════════════════════════════════════════════════════════════════


def _is_json_text(value: str) -> bool:
    try:
        json.loads(value)
    except (TypeError, ValueError):
        return False
    return True


_UUID_RE = re.compile(r"^[0-9a-f]{32}$", re.I)
#: The largest value each integer column's declared type can hold — the `22003`
#: boundary, shared by every numeric shape (int, float and Decimal alike).
_INT_LIMITS = {
    "smallint": 2 ** 15 - 1,
    "smallserial": 2 ** 15 - 1,
    "integer": 2 ** 31 - 1,
    "serial": 2 ** 31 - 1,
    "bigint": 2 ** 63 - 1,
    "bigserial": 2 ** 63 - 1,
}
_INT_LITERAL_RE = re.compile(r"^-?\d+$")


def _parse_iso(value: str) -> object:
    """`value` as a datetime, or raise `ValueError` — Postgres's own verdict.

    `Z` is normalised to `+00:00` because `datetime.fromisoformat` predates the
    `Z` spelling on 3.11. This one DOES use `fromisoformat`: a timestamp has no
    equivalent of the ISO-week `date` trap, and the alternative would be a dozen
    near-identical patterns.
    """
    from datetime import datetime

    return datetime.fromisoformat(value.replace("Z", "+00:00"))


#: `date_in`'s accepted spellings that a producer can plausibly emit. ⚠️ NOT
#: `date.fromisoformat`, which on 3.11+ accepts the ISO-WEEK forms (`2026-W05-1`,
#: `2026W051`) that Postgres REFUSES — a fail-open arm is the one direction this
#: file cannot afford (#11075 review round 5, measured on PG 16).
_DATE_PATTERNS = (
    "%Y-%m-%d",
    "%Y%m%d",
    "%Y/%m/%d",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%j",  # the day-of-year form `date_in` takes (`2026-059`)
)


def _parse_date(value: str) -> object:
    """`value` as a date, or raise `ValueError`.

    `date_in` accepts all of these and TRUNCATES a timestamp, so refusing them
    would be a false red on the first `date` column. The VALUE is validated, not
    the shape: `2026-02-30` matches any pattern and Postgres refuses it (`22008`).
    """
    from datetime import datetime

    text = value.strip()
    for pattern in _DATE_PATTERNS:
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    raise ValueError(f"not a date Postgres would accept: {value!r}")


def _accepts(declared: str, value: Any) -> bool:
    """Would Postgres accept `value` (as the driver sends it) in `declared`?

    Deliberately NOT permissive, but not over-strict either: a FALSE red is the
    worst outcome for this pin, because its obvious repair is "exempt the
    column, or revert the narrowing" — the outage the pin exists to prevent
    (#11075). So each arm names a driver/Postgres behaviour and admits the
    Python shapes a real producer can bind; anything that falls through is
    REFUSED, so a column of a type this predicate does not know cannot pass by
    default (the vocabulary closure test is what stops that from being silent).
    """
    from datetime import date, datetime
    from decimal import Decimal

    if value is None:  # a NULL is acceptable to every column, array or not
        return True
    declared = declared.lower()
    if declared.endswith("[]"):
        return isinstance(value, (list, tuple))
    if declared in ("text", "varchar", "character varying"):
        return isinstance(value, str)
    if declared == "uuid":
        # Parsed, like the timestamp arm: `uuid` is in the widened vocabulary, so
        # this arm is what greets the first such column, and "any string" would
        # certify a value Postgres refuses with `22P02`. The COMPACT and BRACED
        # spellings are accepted too — `uuid_in` takes them, so refusing them
        # would be a false red on a correct tree.
        from uuid import UUID

        if isinstance(value, UUID):
            return True  # psycopg binds a `uuid.UUID` natively
        if not isinstance(value, str):
            return False
        return bool(_UUID_RE.match(value.strip().strip("{}").replace("-", "")))
    if declared == "date":
        if isinstance(value, datetime):
            return True  # a datetime carries a date; Postgres accepts the cast
        if isinstance(value, date):
            return True
        if not isinstance(value, str):
            return False
        # VALUE, not shape: `2026-02-30` matches any reasonable pattern and is
        # refused by Postgres (`22008`).
        try:
            _parse_date(value)
        except ValueError:
            return False
        return True
    if declared in ("jsonb", "json"):
        if isinstance(value, str):
            # sent as `text`; `text → jsonb` PARSES it (#10593's 22P02)
            return _is_json_text(value)
        # A bool/number is sent with its own type OID and there is no
        # bool/int/float → jsonb implicit cast (#9264's 42804); a `dict`/`list`
        # is JSON-serialised by the writer before it is bound.
        return isinstance(value, (dict, list))
    if declared in ("integer", "bigint", "smallint", "serial", "bigserial",
                    "smallserial"):
        if isinstance(value, bool):
            return False
        # ⚠️ The RANGE applies to every numeric shape, not only to `float`: an
        # `int`/`Decimal` beyond the column's range is `22003` exactly as a float
        # is, and a bare `return True` here would certify a row Postgres drops —
        # the fail-open direction, i.e. the class this pin exists to catch
        # (#11075 review round 5, measured on PG 16 for 2**31 and Decimal 1e400).
        limit = _INT_LIMITS.get(declared, _INT_LIMITS["bigint"])
        if isinstance(value, int):
            return -limit - 1 <= value <= limit
        # `float8 → int4` is an ASSIGNMENT cast, so Postgres ACCEPTS any
        # in-range float and ROUNDS it. Refusing a non-integral float here would
        # be a false red on a correct tree — the direction this file calls the
        # worse error, because its obvious repair is the exemption the file
        # exists to make unreachable. (A lossy value is the producer's problem,
        # not a refusal.)
        if isinstance(value, float):
            # `float8 → int4` is an assignment cast that ROUNDS, but NaN/±Inf/
            # 1e300 are `22003` — and `json.loads` accepts `NaN`/`Infinity`
            # literals by default, so a producer really can hand one over
            # (#11075 review round 4).
            return math.isfinite(value) and abs(value) <= limit
        if isinstance(value, Decimal):
            # `numeric → int4` is also an assignment cast — with the same range.
            return value.is_finite() and abs(value) <= limit
        # A string literal is coerced by the assigned column type (`'3'` into an
        # `integer` column IS accepted), so the arm matches that rather than
        # claiming a refusal that does not happen.
        return isinstance(value, str) and bool(_INT_LITERAL_RE.match(value.strip()))
    if declared == "boolean":
        return isinstance(value, bool)
    if declared in ("double precision", "real", "numeric", "decimal"):
        return (isinstance(value, (int, float, Decimal))
                and not isinstance(value, bool))
    if declared in ("timestamptz", "timestamp", "timestamp with time zone",
                    "timestamp without time zone"):
        if isinstance(value, datetime):
            return True
        if not isinstance(value, str):
            return False
        # A str is PARSED by the cast: a non-date string is `22007`, so the VALUE
        # is checked rather than its shape alone — `2026-13-45` matches the shape
        # and is refused by Postgres. This is what reds on the corpus's
        # placeholder `"ts": "T"`.
        try:
            _parse_iso(value)
        except ValueError:
            return False
        return True
    if declared == "bytea":
        return isinstance(value, (bytes, bytearray))
    return False


def _as_the_writer_sends(declared_type: str, value: Any) -> Any:
    """`value` after the writer's `jsonb` encoding rule, under `declared_type`.

    The bound parameters come from `replay_plan`, which encoded them against the
    LIVE schema. A mutation arm judges the same corpus against a DIFFERENT
    schema, so the encoding has to be re-applied under THAT one — otherwise the
    mutation silently also changes the writer's behaviour, and the arm would red
    on a difference the mutation never made. Idempotent for already-valid JSON
    text (#9548's `json.dumps` arm), so the live run is unchanged.
    """
    if declared_type == "jsonb" and isinstance(value, str) and not _is_json_text(value):
        return json.dumps(value)
    return value


def _mismatches(declared: dict[str, dict[str, str]]) -> list[str]:
    judged, _ = _enumeration()
    found = []
    for table, column, value in judged:
        if table not in declared or column not in declared[table]:
            continue
        type_name = declared[table][column]
        sent = _as_the_writer_sends(type_name, value)
        if not _accepts(type_name, sent):
            found.append(
                f"{table}.{column}: declared {type_name!r}, "
                f"writer binds {type(sent).__name__} {sent!r}"
            )
    return found


# ════════════════════════════════════════════════════════════════════════════
# 3. The gate
# ════════════════════════════════════════════════════════════════════════════


def test_every_bound_value_is_acceptable_to_its_declared_column():
    """The pin. A value the column's declared type cannot hold reds HERE."""
    declared = rp.column_types()
    assert declared, "the migrations yielded no declared types"
    mismatches = _mismatches(declared)
    assert mismatches == [], (
        "the record's write path binds a value its column's DECLARED type "
        "cannot accept — this is the #9264 / #10593 row-drop class:\n  "
        + "\n  ".join(mismatches)
    )


def test_the_pin_judges_a_real_population():
    """A vacuous pin is a green pin. The enumerated population is asserted.

    Without this, a refactor that made `_bindings` return `[]` (or that emptied
    the corpus) would leave the gate above passing over NOTHING — the failure
    mode every one of these pins has to refuse.
    """
    declared = rp.column_types()
    judged, _expressions = _enumeration()
    # ⚠️ The floor is set just under the MEASURED population (544 values, 10
    # tables) rather than at a round number: a floor of 80 could not see
    # `_bindings` dying, which silently removes the ~321 values that reach the
    # pin through the TEXT path only (the rest arrive via the writer's own
    # `param_columns`) — a 59 % shrink with every test still green (#11075
    # review round 4, measured).
    assert len(judged) >= 500, f"only {len(judged)} bound values were judged"
    assert len({table for table, _c, _v in judged}) >= 10
    for table, column, _value in judged:
        assert column in declared.get(table, {}), (
            f"{table}.{column} is written by the projection and is in NO "
            "migration of a record table"
        )
    # Both incident columns are in the JUDGED population — the pin is not
    # pointed at a corner of the schema where neither incident lived.
    columns = {(table, column) for table, column, _value in judged}
    assert ("session", "capture_redactions") in columns, (
        "the #9264 column is not judged — the pin says nothing about the shape "
        "that dropped rows"
    )
    # ⚠️ The narrative table's copy of the SAME column, which the #9264 carrier
    # (`SessionRecorded.capture_redactions`) binds on the same statement batch.
    # It is reachable ONLY through the producer's snake_case spelling; a corpus
    # that spells it camelCase leaves it outside the pin with every test green
    # (#11075, measured with a `boolean` column and 11 tests passing).
    assert ("session_narrative", "capture_redactions") in columns, (
        "the narrative table's `capture_redactions` is not judged — the corpus "
        "has lost the producer's snake_case spelling, so a declared type that "
        "cannot hold the count would drop every narrative row unseen"
    )
    assert ("point", "search_keys") in columns, (
        "the #10593 column is not judged — the pin says nothing about the shape "
        "that dropped rows"
    )


# ════════════════════════════════════════════════════════════════════════════
# 4. Closure over the migration set — a new column with no expectation reds
# ════════════════════════════════════════════════════════════════════════════

#: Declared columns the corpus's record payloads never bind a Python value to,
#: so this pin makes NO claim about them. It is not an exemption list and it
#: carries no per-column escape: every entry is a column of a record table that
#: the registry's minimal payloads do not populate, and the assertion below is
#: EXACT in both directions, so
#:   * a column ADDED to a migration lands in none of the three sets → RED
#:     (the closure property: a third instance cannot ship silently),
#:   * an entry that the corpus DOES judge → RED (the list cannot rot into a
#:     stale exemption),
#:   * an entry for a column that no migration declares → RED.
#: ⚠️ What the gap means, stated plainly rather than implied: a producer that
#: sends a wrong-typed value for one of these columns is NOT caught here. The
#: honest fix is a corpus record that carries the property (a producer's own
#: payload, not a value invented here — an invented value proves only that the
#: predicate agrees with itself).
NOT_BOUND_BY_A_PYTHON_VALUE: frozenset[str] = frozenset({
    # #16191. The compatibility triggers own these provenance flags. They
    # never travel in the journal or bind a value from a Python producer.
    "point._skos_kind_auto",
    "subject._skos_kind_auto",
    "object._skos_kind_auto",
    "event._skos_kind_auto",
    "source._skos_kind_auto",
    "source._skos_genre_auto",
    # ── the vector move (#11642) ────────────────────────────────────
    # GENERATED ALWAYS AS (record_embedding_vector(embedding)) STORED on each
    # table, so NO Python value can ever be bound to it: Postgres refuses a
    # write that names a generated column (`column "embedding_vec" can only be
    # updated to DEFAULT`, measured), which is why `record_projection.
    # GENERATED_COLUMNS` drops a payload key of this name instead of binding it.
    # It is enumerated here because it is a DECLARED column of the record — the
    # closure above requires every one to be judged, an expression, or named.
    "event.embedding_vec",
    "point.embedding_vec",
    "source.embedding_vec",
    # ── the two fingerprints the RECORD derives (#13220) ─────────────
    # `object`/`subject` now carry `embedding` + `embedding_vec` (owner ruling
    # 2026-11-17). The GENERATED halves are the same shape as the three above.
    # ⚠️ `object.embedding`/`subject.embedding` have NO Python value in this
    # corpus for a DIFFERENT reason than the generated pair: their value is
    # derived by the WRITE SEAM (`record_writer.derived_embedding_columns`) and
    # travels into the plan as the `derived` argument to `replay_plan`, never as
    # a record payload — deliberately, so that a DB-free pin's statement set does
    # not depend on whether an embedder happened to load in the environment
    # (`replay_plan`'s `derived` docstring). The derived value is judged where it
    # is produced: `tests/test_13220_record_label_embeddings.py` binds it and
    # asserts the JSON-text encoding a `jsonb` column requires.
    "object.embedding",
    "object.embedding_vec",
    "subject.embedding",
    "subject.embedding_vec",
    # ── the change feed's record home (#13094) ──────────────────────
    # A database DEFAULT (`now()`), so no Python value is ever bound: the mirror's
    # INSERT names seven columns and this is not one of them. It is enumerated
    # here because it is a DECLARED column of the record — the closure above
    # requires every one to be judged, an expression, or named.
    "graph_event.recorded_at",
    # #16378 Slice 2: the binding table's application-order column is a
    # database DEFAULT (`nextval(...)`), never bound by a Python producer.
    "session_delivery_binding.ordinal",
    # ── event ───────────────────────────────────────────────────────
    # #12949: every record-producing Event writer states these six in the
    # journal payload, but the record placement records only stated values —
    # a legacy/minimal EventRecorded payload (and this corpus's own minimal
    # one) leaves them NULL, so they stay outside the bound-value set.
    "event.captured_at",
    "event.classification_level",
    "event.content",
    "event.embedding",
    "event.embedding_repair_failed_at",
    "event.ended_at",
    "event.event_status",
    "event.format",
    "event.is_episodic",
    "event.is_operator",
    "event.keywords",
    "event.mined_at",
    "event.mined_hash",
    "event.name",
    "event.object",
    "event.parent_event",
    "event.participants",
    "event.session_id",
    "event.source_file",
    "event.source_ref",
    "event.started_at",
    "event.story_arc",
    "event.subject",
    "event.summary",
    "event.updated_at",
    # ── journal_event ───────────────────────────────────────────────
    "journal_event.node_key",
    "journal_event.node_label",
    # ── node_identity ───────────────────────────────────────────────
    # created_at is covered by the writer's live and replay SQL expressions.
    "node_identity.key_property",
    # ── object ──────────────────────────────────────────────────────
    "object.canonical_name",
    "object.complexity",
    "object.created_at",
    "object.issue_number",
    "object.repo",
    "object.routed_product",
    "object.routed_role",
    "object.routed_team",
    "object.title",
    "object.url",
    "object.ux_rating",
    # ── point ───────────────────────────────────────────────────────
    "point.amount_minor",
    "point.annotator_consistency",
    "point.annotator_directness",
    "point.annotator_precision",
    "point.assessor",
    "point.authored_by",
    "point.baseline_alpha",
    "point.baseline_beta",
    "point.baseline_source",
    "point.currency",
    "point.dedup_candidate",
    "point.dedup_method",
    "point.dedup_reviewed",
    "point.dedup_similarity",
    "point.dedup_target_id",
    "point.direction",
    "point.embedding_verbatim",
    "point.event_id",
    "point.extracted_from",
    "point.goal_state",
    "point.grounding",
    "point.ingested_at",
    "point.label",
    "point.lme_question_id",
    "point.minor_unit_exponent",
    "point.mitigation_strength",
    "point.promoted_at",
    "point.provenance_source",
    "point.quote",
    "point.reviewed",
    "point.search_tsv",
    "point.source_date",
    "point.source_harness",
    "point.source_session",
    "point.source_turn_id",
    "point.source_version_transit",
    "point.span_end",
    "point.span_start",
    "point.tags",
    "point.target_source",
    "point.temporal_candidate",
    "point.temporal_replacement",
    "point.temporal_reviewed",
    "point.temporal_target_id",
    "point.temporal_target_ids",
    "point.valid_from",
    "point.verbatim",
    "point.when",
    # ── relation ────────────────────────────────────────────────────
    "relation.batch_id",
    "relation.confidence",
    "relation.direction",
    "relation.id",
    "relation.label",
    "relation.source_version",
    "relation.weight",
    # ── session ─────────────────────────────────────────────────────
    "session.actor_user_id",
    "session.capture_extractor",
    "session.capture_lane",
    "session.capture_ok",
    "session.client_captured_at",
    "session.client_captured_at_source",
    "session.commit_count",
    "session.created_at",
    "session.draft_count",
    "session.entity_links_attempted",
    "session.entity_links_created",
    "session.harness",
    "session.machine_id",
    "session.model",
    "session.updated_at",
    "session.value_nodes_created",
    "session.value_nodes_held",
    # ── source ──────────────────────────────────────────────────────
    "source._search_text",
    "source.about_entities",
    "source.authored_by",
    "source.captured_at",
    "source.created_at",
    "source.credibility_tier",
    "source.document_kind",
    "source.document_knowledge_domain",
    "source.domain",
    "source.embedding",
    "source.event_id",
    "source.external_id",
    "source.format",
    "source.governing_agreement",
    "source.ingested_at",
    "source.is_episodic",
    "source.managed_by",
    "source.name",
    "source.needs_extraction",
    "source.owned_by",
    "source.provenance_spans",
    "source.raw_state",
    "source.raw_state_at",
    "source.session_id",
    "source.source_date",
    "source.source_path",
    "source.status",
    "source.story_arc",
    "source.summary",
    "source.team",
    "source.title",
    "source.topics",
    "source.updated_at",
    "source.url_aliases",
    # ── subject ─────────────────────────────────────────────────────
    "subject.created_at",
    "subject.superseded_at",
    "subject.superseded_by",
    # ── concept_scheme & concept (#15781) ───────────────────────────
    "concept_scheme.created_at",   # database DEFAULT now()
    "concept_scheme.updated_at",   # database DEFAULT now() / SQL now() on conflict
    "concept.node_label",          # database DEFAULT 'Concept'
    "concept.created_at",          # database DEFAULT now()
    "concept.embedding_vec",       # GENERATED ALWAYS AS (record_embedding_vector(embedding)) STORED
    # Session leases and progress are written by extraction_checkpoint.Store,
    # outside the journal fold, just like the capture intake queue below.
    "extraction_checkpoints.org_id",
    "extraction_checkpoints.graph_id",
    "extraction_checkpoints.session_key",
    "extraction_checkpoints.owner_token",
    "extraction_checkpoints.expires_at",
    "extraction_checkpoints.progress",
    # ── capture_intake (#14712) ─────────────────────────────────────
    # The durable capture-intake queue row, written by a SECOND writer of record
    # columns (`capture_intake.RecordIntakeStore`) rather than by the
    # journal->record fold, so the replay corpus never binds a value to any of
    # them. Named here (the closure requires every declared column to be judged,
    # an expression, or named) rather than exempted from the record schema.
    "capture_intake.org_id",
    "capture_intake.graph_id",
    "capture_intake.item_id",
    "capture_intake.graph",
    "capture_intake.session_id",
    "capture_intake.staged_path",
    "capture_intake.content_sha256",
    "capture_intake.enqueued_at",
    "capture_intake.attempts",
    "capture_intake.state",
    "capture_intake.last_error",
    "capture_intake.failed_at",
    "capture_intake.rearms",
    "capture_intake.claimed_at",
    "capture_intake.next_attempt_at",
    "capture_intake.last_rearmed_at",
    # ── record_vector_coverage (#13632) ─────────────────────────────
    # Timestamps written by database `now()` in `COVERAGE_UPSERT_SQL`; the
    # remaining seven bound columns live in `WRITTEN_BY_THE_COVERAGE_CONTRACT`.
    "record_vector_coverage.verified_at",
    "record_vector_coverage.updated_at",
    # ── memory_injection_events & memory_feedback_judgements (#17224) ──
    # Written by the direct-SQL feedback seam (`tortoise.memory_feedback`), not
    # by the journal->record fold, so the replay corpus never binds a value to
    # any of them (same class as capture_intake above). Ids/created_at use DB
    # defaults; the rest are bound by memory_feedback's INSERT statements,
    # which `tests/test_memory_injection_feedback_17224.py` pins.
    "memory_injection_events.id",
    "memory_injection_events.org_id",
    "memory_injection_events.graph_id",
    "memory_injection_events.session_id",
    "memory_injection_events.turn_index",
    "memory_injection_events.surface",
    "memory_injection_events.surfaced_ids",
    "memory_injection_events.surfaced_scores",
    "memory_injection_events.strategy",
    "memory_injection_events.latency_ms",
    "memory_injection_events.degraded_reason",
    "memory_injection_events.created_at",
    "memory_feedback_judgements.id",
    "memory_feedback_judgements.event_id",
    "memory_feedback_judgements.org_id",
    "memory_feedback_judgements.graph_id",
    "memory_feedback_judgements.tier",
    "memory_feedback_judgements.verdict",
    "memory_feedback_judgements.miss_cause",
    "memory_feedback_judgements.entity_id",
    "memory_feedback_judgements.confidence",
    "memory_feedback_judgements.created_at",
    # ── outcome_sink_receipts (#17571 Stage 1) ──────────────────────
    # Dedicated append-only table for talking-point outcome receipts (Option
    # B-tx), written by direct SQL in the hosted outcome-sink driver (Stage 2)
    # rather than by the journal->record fold, so the replay corpus never binds
    # values to these columns (same class as capture_intake and memory_feedback).
    "outcome_sink_receipts.org_id",
    "outcome_sink_receipts.graph_id",
    "outcome_sink_receipts.receipt_id",
    "outcome_sink_receipts.metrics_window",
    "outcome_sink_receipts.event_id",
    "outcome_sink_receipts.schema_version",
    "outcome_sink_receipts.payload_json",
    "outcome_sink_receipts.cache_fold_disclosure",
    "outcome_sink_receipts.commit_attempt_id",
    "outcome_sink_receipts.created_at",
})


#: Columns written by a SECOND writer of record columns: the ordinal ALLOCATOR
#: (#12894). It is not part of the journal→record fold (`replay_plan`'s corpus),
#: so the enumeration above cannot judge it — but every one of its columns is
#: bound by the allocator's ONE statement, whose parameters are
#: `(text[] event_types, jsonb[] payloads, timestamptz[] recorded_at, n, org_id,
#: graph_id, n, org_id, graph_id)`. Enumerating them here says exactly that, and
#: `test_the_allocator_columns_are_in_its_statement` keeps the claim honest: the
#: names below must appear in `record_allocator.SEED_SQL`/`ALLOCATION_SQL`.
#: ⛔ NOT "or in the table's DDL" (#12894 review cycle 2, P2 — this line and the
#: test's own docstring both used to say so, advertising an escape hatch the
#: assertion had already deleted): the migration CREATES every column of this
#: table, so that disjunct was TRUE for all of them and the test could not fail
#: on its account. The enumeration is about what the ALLOCATOR WRITES.
WRITTEN_BY_THE_ALLOCATOR: frozenset[str] = frozenset({
    "record_cursor.org_id",       # INSERT/UPDATE predicate + inserted value
    "record_cursor.graph_id",     # INSERT/UPDATE predicate + inserted value
    "record_cursor.seq",          # `seq + %s` / `GREATEST(...)`, returned
    "record_cursor.mode",         # database literal per transition ('seeded' …)
    "record_cursor.updated_at",   # `now()` in every writer
})


#: Columns written by a THIRD writer of record columns: the change feed's RECORD
#: MIRROR (#13094). It is not part of the journal→record fold either — a
#: `:GraphEvent` row is a SECOND durable store's row, not a projection of a
#: journal record (a payload-only emit writes one with no journal row at all), so
#: `replay_plan`'s corpus cannot judge these columns. Every one of them is bound
#: by the mirror's ONE statement (`event_record.INSERT_SQL`), whose parameters are
#: `(org_id, graph_id, seq, ts, type, event_id, payload)` in that order.
#: ⛔ `graph_event.recorded_at` is NOT here: it is a database DEFAULT (`now()`),
#: so no Python value is ever bound to it — it is named in
#: `NOT_BOUND_BY_A_PYTHON_VALUE` instead, which is the honest classification.
#: `test_the_mirror_columns_are_in_its_statement` is what keeps this honest: a
#: rename in the INSERT reds instead of sliding through (the #12894 cycle-2 rule).
WRITTEN_BY_THE_RECORD_MIRROR: frozenset[str] = frozenset({
    "graph_event.org_id",     # the record tenant's org half
    "graph_event.graph_id",   # the record tenant's graph half
    "graph_event.seq",        # the store's own allocator coordinate
    "graph_event.ts",         # the node's `ts` property, parsed by timestamptz
    "graph_event.type",       # the node's `type` property
    "graph_event.event_id",   # the node's identity + the PK's third column
    "graph_event.payload",    # the node's `payload` property, JSON-encoded
})


#: Columns written by a FOURTH writer of record columns: the persisted dense-leg
#: coverage contract (#13632). Bound by `record_vector.COVERAGE_UPSERT_SQL`;
#: `verified_at`/`updated_at` use SQL `now()` and live in `NOT_BOUND_BY_A_PYTHON_VALUE`.
WRITTEN_BY_THE_COVERAGE_CONTRACT: frozenset[str] = frozenset({
    "record_vector_coverage.org_id",
    "record_vector_coverage.graph_id",
    "record_vector_coverage.label",
    "record_vector_coverage.record_vectors",
    "record_vector_coverage.graph_vectors",
    "record_vector_coverage.trivial",
    "record_vector_coverage.reason",
})


def test_the_coverage_contract_columns_are_in_its_statement():
    """Every bound column in `WRITTEN_BY_THE_COVERAGE_CONTRACT` must match the
    exact non-`now()` column list of `record_vector.COVERAGE_UPSERT_SQL`."""
    from tortoise import record_vector as rv

    for entry in WRITTEN_BY_THE_COVERAGE_CONTRACT:
        table, _column = entry.split(".", 1)
        assert table == rv.COVERAGE_CONTRACT_TABLE, (
            f"{entry} is enumerated as the coverage contract's, but it writes "
            f"`{rv.COVERAGE_CONTRACT_TABLE}`")
    cols_match = re.search(
        r"INSERT INTO public\.record_vector_coverage\s*\(([^)]+)\)",
        rv.COVERAGE_UPSERT_SQL,
    )
    vals_match = re.search(
        r"VALUES\s*\((.*?)\)\s*ON CONFLICT",
        rv.COVERAGE_UPSERT_SQL,
        re.DOTALL,
    )
    assert cols_match is not None and vals_match is not None
    cols = [c.strip() for c in cols_match.group(1).split(",")]
    vals = [v.strip() for v in vals_match.group(1).split(",")]
    assert len(cols) == len(vals)
    bound = {col for col, val in zip(cols, vals, strict=True) if val == "%s"}
    named = {entry.split(".", 1)[1] for entry in WRITTEN_BY_THE_COVERAGE_CONTRACT}
    assert bound == named, (
        f"`record_vector.COVERAGE_UPSERT_SQL` binds {sorted(bound)} while the "
        f"enumeration names {sorted(named)}")


def test_the_mirror_columns_are_in_its_statement():
    """The enumeration above is checked against the MIRROR's own SQL, not the
    table's DDL — the same rule #12894's cycle-2 finding forced on the
    allocator half: `CREATE TABLE` names every column, so a DDL disjunct could
    never fail."""
    from tortoise import event_record as er

    for entry in WRITTEN_BY_THE_RECORD_MIRROR:
        table, column = entry.split(".", 1)
        assert table == er.GRAPH_EVENT_TABLE, (
            f"{entry} is enumerated as the mirror's, but the mirror writes "
            f"`{er.GRAPH_EVENT_TABLE}`")
        assert re.search(rf"\b{re.escape(column)}\b", er.INSERT_SQL), (
            f"{entry} is named as the mirror's, but `event_record.INSERT_SQL` "
            f"does not write that IDENTIFIER (a rename/removal must red here)")
    # The mirror binds EXACTLY the columns enumerated: a column added to the
    # statement without an entry here would be judged by nobody.
    column_list = er.INSERT_SQL.split("VALUES")[0].rsplit("(", 1)[-1].rstrip(") \n")
    declared = {name.strip() for name in column_list.split(",")}
    named = {entry.split(".", 1)[1] for entry in WRITTEN_BY_THE_RECORD_MIRROR}
    assert declared == named, (
        f"`event_record.INSERT_SQL` binds {sorted(declared)} while the "
        f"enumeration names {sorted(named)}")


def test_the_allocator_columns_are_in_its_statement():
    """The enumeration above is not a free pass: every column it names for the
    allocator must actually be written by the allocator's own SQL — `SEED_SQL`
    or `ALLOCATION_SQL` — and the allocator must not have grown a column nobody
    accounted for. "Created by the migration" is deliberately NOT a substitute
    (see `WRITTEN_BY_THE_ALLOCATOR`): the migration creates every column of the
    table, so that clause could never fail."""
    from tortoise import record_allocator as ra

    for entry in WRITTEN_BY_THE_ALLOCATOR:
        table, column = entry.split(".", 1)
        assert table == ra.RECORD_CURSOR_TABLE
        # ⛔ NO MIGRATION DISJUNCT (#12894 review cycle 1, P2). The third clause
        # used to be `f"{column} " in migrations and "record_cursor" in
        # migrations` — TRUE for every column of a table the migration creates,
        # so "the allocator's SQL actually writes this" could never fail on its
        # account. The enumeration is about what the ALLOCATOR WRITES, so it is
        # checked against the allocator's own statements only.
        # ⛔ WORD BOUNDARIES, not a substring (review cycle 2, P2). A plain
        # `column in <sql>` is satisfied by a RENAME: rewriting `updated_at` to
        # `updated_at_utc` in both statements left this GREEN while the column
        # the registry names no longer existed. An identifier is what the
        # statement writes, so match one.
        written = re.search(rf"\b{re.escape(column)}\b", ra.SEED_SQL) or re.search(
            rf"\b{re.escape(column)}\b", ra.ALLOCATION_SQL)
        assert written, (
            f"{entry} is named as the allocator's, but neither `SEED_SQL` nor "
            f"`ALLOCATION_SQL` writes that IDENTIFIER (a rename/removal must "
            f"red here, not slip through a substring match)")


def test_the_enumeration_accounts_for_every_declared_column():
    """Closure. Every declared column is judged, an expression, or named above."""
    declared = rp.column_types()
    judged, expressions = _enumeration()
    judged_keys = {f"{t}.{c}" for t, c, _v in judged}
    expression_keys = {f"{t}.{c}" for t, c in expressions}
    accounted = (judged_keys | expression_keys
                 | set(NOT_BOUND_BY_A_PYTHON_VALUE)
                 | set(WRITTEN_BY_THE_ALLOCATOR)
                 | set(WRITTEN_BY_THE_RECORD_MIRROR)
                 | set(WRITTEN_BY_THE_COVERAGE_CONTRACT))
    every = {f"{table}.{column}"
             for table, columns in declared.items() for column in columns}

    unaccounted = sorted(every - accounted)
    assert unaccounted == [], (
        "these declared columns are in NO named set — a column the writer can "
        "fill, or a column nothing knows about, must be enumerated before it "
        "can ship:\n  " + "\n  ".join(unaccounted)
        + "\nAdd the record that carries it to the corpus, or name it in "
        "NOT_BOUND_BY_A_PYTHON_VALUE with the reason."
    )
    stale = sorted((set(NOT_BOUND_BY_A_PYTHON_VALUE)
                    | set(WRITTEN_BY_THE_ALLOCATOR)
                    | set(WRITTEN_BY_THE_RECORD_MIRROR)
                    | set(WRITTEN_BY_THE_COVERAGE_CONTRACT)) - every)
    assert stale == [], f"named as not-bound but declared nowhere: {stale}"
    overlapping = sorted(set(NOT_BOUND_BY_A_PYTHON_VALUE)
                         & (judged_keys | expression_keys))
    assert overlapping == [], (
        "these columns are judged by the corpus AND named as not-bound — the "
        f"list has gone stale: {overlapping}"
    )


#: Words that begin a TABLE CONSTRAINT inside a `CREATE TABLE` body, not a column.
_CONSTRAINT_LEADERS = ("constraint", "primary", "unique", "check", "foreign",
                       "exclude", "like")


def test_the_vocabulary_captures_every_column_the_migrations_declare():
    """Closure over the MIGRATION TEXT, not over the reader's own output.

    The closure test above derives "every" from `column_types()`, so on its own
    it cannot see a column of a type OUTSIDE `_DECLARED_TYPE_ALTERNATION` -- such
    a column would be skipped by the reader and therefore absent from both the
    accounting and the unexplained set. This arm scans the SQL with a
    deliberately DUMB reader (a name, then whatever token follows) and requires
    the reader's answer to match what that scan says the LIVE schema holds.

    Four shapes, all read with the same dimness: `CREATE TABLE … ( <col> <type> … )`,
    `ADD COLUMN`, `ALTER COLUMN … TYPE`, and `DROP COLUMN`. ⚠️ Without the last
    two the arm is blind to the ONLY ways a landed table changes shape: `ADD
    COLUMN` is #2782's growth path, `ALTER COLUMN … TYPE` is #9264's reversal,
    and `DROP COLUMN` is #11827's retirement of `public.point.as_of` — a column
    the reader CORRECTLY no longer reports, and which a three-shape arm would
    report as missing on a correct tree.

    ⚠️ ORDERED BY POSITION IN THE MIGRATION TEXT, not grouped by shape, because
    `20261027000001_record_semantic_id_key.sql` drops `node_identity.key_property`
    and re-declares it in ONE `ALTER TABLE` (`GENERATED ALWAYS` cannot be altered
    in place). The LAST event per `(table, column)` decides: a declaration must
    be captured by the reader, and a retirement must be ABSENT from it — so a
    drop the reader ignored reds here rather than passing silently.
    """
    # ⚠️ The directory is passed EXPLICITLY: the file half of this arm reads
    # `MIGRATIONS` and the type half would otherwise read `_migrations_dir()`, so
    # a mutation arm that pointed one at a copy and not the other would red with
    # the WRONG diagnosis ("the rewrite is not applied" for a file the reader
    # never opened) — #11075 review round 5.
    declared = rp.column_types(MIGRATIONS or None)
    loose = re.compile(r'^\s*"?([a-z_][a-z0-9_]*)"?\s+\S', re.M)
    token = (r"(double\s+precision|character\s+varying"
             r"|timestamp\s+(?:with|without)\s+time\s+zone|[a-z_][a-z0-9_]*)"
             r"(\[\])?")
    added = re.compile(
        r'ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?"?([a-z_][a-z0-9_]*)"?'
        r'\s+' + token, re.I)
    retyped = re.compile(
        r'ALTER\s+COLUMN\s+"?([a-z_][a-z0-9_]*)"?\s+TYPE\s+' + token, re.I)
    retired = re.compile(
        r'DROP\s+COLUMN\s+(?:IF\s+EXISTS\s+)?"?([a-z_][a-z0-9_]*)"?', re.I)
    missed: list[str] = []
    #: `(table, column) -> (position, kind, detail)` for the LAST shape event,
    #: position being monotone across the whole migration ORDER (file index then
    #: character offset, so an ADD after a DROP in one statement sorts later).
    events: dict[tuple[str, str], tuple[tuple[int, int], str, str]] = {}
    #: `(table, column) -> type of the LAST `ALTER COLUMN … TYPE` over the WHOLE
    #: migration set. ⚠️ Hoisted out of the per-file loop on purpose: a landed
    #: migration is never edited, so a genuine SECOND retype always arrives in a
    #: NEW file — a per-file "last wins" reds on the earlier file's rewrite,
    #: against a reader that is right (#11075 review round 4, measured).
    rewrites: dict[tuple[str, str], str] = {}

    def note(table, column, position, kind, detail):
        if (table, column) not in events or position >= events[(table, column)][0]:
            events[(table, column)] = (position, kind, detail)

    for index, name in enumerate(rp.RECORD_MIGRATIONS):
        path = MIGRATIONS / name
        if not path.exists():
            continue
        sql = rp._strip_sql_comments(path.read_text(encoding="utf-8"))
        for table, body in rp._TABLE_RE.findall(sql):
            if table not in rp.THE_RECORD_TABLES:
                continue
            for found in loose.finditer(body):
                column = found.group(1)
                if column in _CONSTRAINT_LEADERS:
                    continue
                note(table, column, (index, found.start()), "declared",
                     f"{table}.{column} ({name})")
        # ⚠️ The dumb forward-shape reader, INDEPENDENT of `_ALTER_ADD_COLUMN_RE`:
        # inheriting the reader's own prefix regex would make this arm blind to
        # any spelling the reader misses — `ALTER TABLE ONLY public.point …`
        # (pg_dump's canonical form) and `ALTER TABLE "public"."point" …` both
        # reproduce the "green with nothing known" hole (#11075 review round 3).
        dumb_alter = re.compile(
            r'ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?'
            r'(?:"?public"?\.)?"?([a-z_][a-z0-9_]*)"?(.*?);', re.S | re.I)
        for found_alter in dumb_alter.finditer(sql):
            table = found_alter.group(1)
            if table not in rp.THE_RECORD_TABLES:
                continue
            alter_body = found_alter.group(2)
            for found in added.finditer(alter_body):
                column = found.group(1)
                type_token = re.sub(
                    r"\s+", " ", found.group(2).strip().lower()
                ) + (found.group(3) or "")
                note(table, column, (index, found_alter.start() + found.start()),
                     "declared",
                     f"{table}.{column} (forward ADD COLUMN in {name}, "
                     f"type {type_token!r} — the column is not captured at all)")
            for found in retired.finditer(alter_body):
                note(table, found.group(1),
                     (index, found_alter.start() + found.start()),
                     "retired",
                     f"{table}.{found.group(1)} (RETIRED by DROP COLUMN in "
                     f"{name}, but the reader still reports it)")
            for found in retyped.finditer(alter_body):
                column = found.group(1)
                type_token = re.sub(
                    r"\s+", " ", found.group(2).strip().lower()
                ) + (found.group(3) or "")
                note(table, column, (index, found_alter.start() + found.start()),
                     "declared",
                     f"{table}.{column} (forward REWRITE in {name} to "
                     f"{type_token!r} — the column is not captured at all)")
                # LAST rewrite (over the WHOLE set) wins, matching
                # `_declared_types_for_dir`'s documented rule.
                rewrites[(table, column)] = type_token
    for (table, column), (_position, kind, detail) in events.items():
        present = column in declared.get(table, {})
        if (kind == "declared" and not present) or (kind == "retired" and present):
            missed.append(detail)
    for (table, column), type_token in rewrites.items():
        if table in declared and column in declared[table] and (
                declared[table][column] != type_token):
            missed.append(
                f"{table}.{column} (forward REWRITE to {type_token!r}, but "
                f"the reader reports {declared[table][column]!r} — the "
                "rewrite is not applied)")
    assert missed == [], (
        "these columns are DECLARED in a migration and were not captured by "
        "`_DECLARED_TYPE_ALTERNATION`, so they are outside every pin -- widen "
        "the vocabulary:\n  " + "\n  ".join(missed)
    )

def test_comment_stripping_is_what_keeps_a_DOWN_direction_out_of_the_read():
    """The stripper is load-bearing, and this is the input that proves it.

    Both narrowing migrations record their reversal in a trailing comment. A
    reader that parses the raw file sees the UP narrowing and the DOWN reversal
    and keeps whichever comes LAST -- the DOWN -- i.e. the superseded type.
    """
    sql = (
        "ALTER TABLE public.point\n"
        "    ALTER COLUMN search_keys TYPE text;\n"
        "/*\n"
        "  ALTER TABLE public.point\n"
        "      ALTER COLUMN search_keys TYPE jsonb;\n"
        "*/\n"
        "DO $$ BEGIN -- not a comment inside the body\n"
        "  EXECUTE 'x'; END $$;\n"
    )
    stripped = rp._strip_sql_comments(sql)
    assert "TYPE jsonb" not in stripped, stripped
    assert "TYPE text" in stripped
    # A `$$`-quoted body is kept VERBATIM, because that is where both narrowing
    # migrations put the `ALTER COLUMN ... TYPE` the reader must see: a stripper
    # that edited inside a dollar-quoted block would be the thing that hid it.
    # (A commented-out ALTER there cannot be misread anyway: its `--` prefix
    # breaks the `\s+` joins the statement regexes need.)
    assert "not a comment inside the body" in stripped
    assert "EXECUTE 'x'; END $$;" in stripped
    # An E-literal's escaped quote does not desynchronise the scanner.
    escaped = "COMMENT ON COLUMN public.t.c IS E'it\\'s';\n-- ALTER COLUMN x TYPE jsonb\n"
    assert "ALTER COLUMN x TYPE jsonb" not in rp._strip_sql_comments(escaped)
    # ⚠️ A PLAIN literal ending in a backslash is COMPLETE under
    # `standard_conforming_strings=on`, so the scanner must leave quote mode and
    # strip what follows. This is the case the always-armed escape got wrong
    # (#11075 review round 2), and without this assertion the bug is unpinned.
    plain = ("COMMENT ON COLUMN public.point.id IS 'C:" + chr(92) + "';\n"
             "/* ALTER COLUMN search_keys TYPE jsonb */\n")
    assert "TYPE jsonb" not in rp._strip_sql_comments(plain)
    # ⛔ POSTGRESQL NESTS BLOCK COMMENTS, so the FIRST `*/` does not end one.
    # `find("*/")` (the whole implementation until #13354) closed the outer
    # comment at the INNER terminator, leaving a commented-out declaration in the
    # text as CODE — measured on the props-ban pin, whose read then took a
    # disabled `ADD CONSTRAINT` for an executed one. The nesting case is pinned
    # HERE, with the function it belongs to, rather than only in that pin's file.
    # ⛔ A DOUBLE-QUOTED IDENTIFIER IS DATA: `'`, `;`, `--`, `/*` inside one must
    # not open a literal, a statement or a comment. Before the scanner skipped them,
    # `"a--b"` became a line comment and deleted the rest of its line — measured on
    # the props-ban read, where a real DROP on that line vanished from both the
    # parse and the guard's count (silent green).
    for hostile in ('a--b', 'a;b', "a'b", 'a/*b'):
        # The DDL after the identifier sits on the SAME line, so a `--` (which ends
        # at the newline) can actually be exercised — round 14 P3 measured that a
        # next-line-only template stayed green for `--`.
        ident = ('ALTER TABLE public.t RENAME COLUMN "' + hostile
                 + '" TO c; ALTER TABLE public.q DROP CONSTRAINT k;\n-- tail\n')
        stripped = rp._strip_sql_comments(ident)
        assert "DROP CONSTRAINT k" in stripped, (
            f"a double-quoted identifier containing {hostile!r} swallowed real DDL "
            f"on its own line: {stripped!r}")
        assert "tail" not in stripped, (
            f"the comment after the identifier was not stripped ({hostile!r})")

    # ⛔ THE `E` OF A PRECEDING WORD IS NOT AN ESCAPE PREFIX: `LIKE'C:\'` armed
    # backslash-escapes, so the literal swallowed the rest of the file and DDL
    # after it became invisible (round 11, measured on the props-ban read). The
    # prefix must be a free-standing `e`/`E`.
    word_prefix = "SELECT 1 FROM n WHERE x LIKE'C:" + chr(92) + "';\n-- later\n"
    # Under the bug the literal stays OPEN to EOF, so the comment is inside it and
    # `later` survives; when the literal ends at its closing quote the comment is
    # stripped, which is what must happen.
    assert "later" not in rp._strip_sql_comments(word_prefix), (
        "a word-final `E` (`LIKE`) armed escapes and the literal swallowed the "
        "rest of the file")
    real_escape = "SELECT E'a" + chr(92) + "'--b';"
    assert "--b" in rp._strip_sql_comments(real_escape), (
        "a real `E'…'` escape stopped escaping — the `--` inside the literal was "
        "read as a comment")

    nested = (
        "ALTER TABLE public.point\n"
        "    ALTER COLUMN search_keys TYPE text;\n"
        "/* history:\n"
        "   /* moved here from 2026-10 */\n"
        "   ALTER TABLE public.point ALTER COLUMN search_keys TYPE jsonb;\n"
        "*/\n")
    stripped = rp._strip_sql_comments(nested)
    assert "TYPE jsonb" not in stripped, (
        "a NESTED block comment ended at the inner `*/`, so its body stayed in the "
        f"text as code: {stripped!r}")
    assert "TYPE text" in stripped, "the nesting scan swallowed the live statement"


def test_the_stripper_is_load_bearing_at_the_PARSE_level(tmp_path):
    """Disabling the stripper must change what `column_types()` READS.

    The synthetic cases above prove the scanner's own behaviour; this proves the
    scanner matters to the READER, which is the claim that keeps it from being
    deletable. A narrowing migration is copied with its own DOWN direction
    re-attached as a BLOCK comment — the shape whose `--`-free formatting does
    not happen to break the `\\s+` joins — and the reader must still report the
    narrowed type.
    """
    copy = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS, copy)
    target = copy / "20261102000002_record_point_search_keys_text.sql"
    target.write_text(
        target.read_text(encoding="utf-8")
        # A PLAIN literal ending in a backslash, so the fixture exercises the
        # escape rule as well as the block comment.
        + "\nCOMMENT ON COLUMN public.point.id IS 'C:" + chr(92) + "';\n"
        + "/*\n  ALTER TABLE public.point\n"
          "      ALTER COLUMN search_keys TYPE jsonb;\n*/\n",
        encoding="utf-8",
    )
    assert rp.column_types(copy)["point"]["search_keys"] == "text", (
        "a DOWN direction recorded as a block comment was read as the UP type "
        "-- the stripper is not doing the one job it exists for"
    )
    # And the DOWN text really was present in the file, so the assertion above
    # is not passing because the fixture never carried it.
    assert "ALTER COLUMN search_keys TYPE jsonb" in target.read_text(
        encoding="utf-8")


def test_the_reader_sees_the_two_narrowings_that_broke_production():
    """The anti-false-red arm: the pin must read the NARROWED type, not the base.

    A reader that only understood `CREATE TABLE` reports `jsonb` for both of
    these, and the only ways to make it green — exempt the column, or revert the
    narrowing — re-create the outage (#11075).
    """
    declared = rp.column_types()
    assert declared["point"]["search_keys"] == "text"
    assert declared["session"]["capture_redactions"] == "integer"
    # …and the encoding rule reads the SAME map, so the two cannot disagree.
    assert "search_keys" not in rp.jsonb_columns()
    assert "capture_redactions" not in rp.jsonb_columns()


# ════════════════════════════════════════════════════════════════════════════
# 5. The mutation arms — the pin is not vacuous
# ════════════════════════════════════════════════════════════════════════════


def _tree_without_narrowings(tmp_path: Path) -> Path:
    """A copy of the migrations with the narrowing files REMOVED.

    The copy keeps every `CREATE TABLE` (so the schema is complete) and drops
    only the two forward narrowings, which reproduces the pre-fix schema — the
    state each incident shipped from. `column_types()` skips a missing file, so
    the base declaration is what the reader sees.
    """
    copy = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS, copy)
    for name in NARROWING_MIGRATIONS:
        (copy / name).unlink()
    return copy


def test_the_9264_arm_reds_when_the_capture_column_is_jsonb_again(tmp_path):
    """`jsonb` ← integer (`42804`): the pin finds it. #9264's live shape.

    ⚠️ This is the arm that still CAN drop rows: `_jsonb_or_scalar` encodes a
    `dict`/`list`/`str`, but passes a numeric scalar through untouched, so an
    integer bound to a `jsonb` column is refused by Postgres exactly as it was
    in #9264. The value is the corpus's producer value
    (`capture_redactions: 3`, the producer's own spelling — see `_corpus`),
    so what reds is the real bound parameter, not a value built for the test.
    """
    reverted = rp.column_types(_tree_without_narrowings(tmp_path))
    assert reverted["session"]["capture_redactions"] == "jsonb", (
        "the mutation did not take — the fixture no longer reproduces #9264"
    )
    mismatches = _mismatches(reverted)
    assert any(m.startswith("session.capture_redactions: declared 'jsonb'")
               for m in mismatches), (
        "the pin did NOT red on a `jsonb` column fed an integer — it is vacuous "
        f"for the #9264 shape. reported: {mismatches}"
    )
    # …and the CURRENT tree is green on the same value, so the arm discriminates
    # on the DECLARED TYPE rather than on the corpus.
    assert not any(m.startswith("session.capture_redactions: ")
                   for m in _mismatches(rp.column_types()))


def test_the_10593_arm_is_CLOSED_AT_THE_WRITER_and_that_is_pinned(tmp_path):
    """`jsonb` ← the flat space-joined string: no longer a drop, on purpose.

    #11075 asks for this arm to red on a reverted `search_keys` narrowing. It
    does not, and it must not: since #9548 the writer JSON-quotes a string bound
    to a `jsonb` column, so the reverted column would ACCEPT the producer's
    value. What is asserted instead is the honest pair:

      * the RAW string would be refused (`22P02`) — the incident's mechanism,
        which is why the column was narrowed in the first place;
      * the ENCODED value the writer now sends is accepted — so a revert of the
        narrowing is not a row-drop, and a pin that reddened there would be red
        on a correct tree.
    """
    raw = "the session capture redactions"
    assert not _accepts("jsonb", raw), (
        "a non-JSON string must be refused by a jsonb column (22P02) — that is "
        "#10593's mechanism"
    )
    # `payload` is a real `jsonb` column (`journal_event.payload`), so this is
    # the writer's own encoding arm and not a name invented for the test.
    assert "payload" in rp.jsonb_columns()
    encoded = rp._jsonb_or_scalar("payload", raw)
    assert isinstance(encoded, str) and _is_json_text(encoded)
    assert _accepts("jsonb", encoded), (
        "the writer's own encoding must be acceptable to a jsonb column; if "
        "this fails the ENCODING is gone and a reverted narrowing drops rows "
        "again"
    )
    # The stated indicator, measured: with the narrowing reverted, the pin does
    # NOT red for `search_keys` — because the writer's encoding rescues it.
    reverted = rp.column_types(_tree_without_narrowings(tmp_path))
    assert reverted["point"]["search_keys"] == "jsonb"
    assert not any(m.startswith("point.search_keys: ")
                   for m in _mismatches(reverted)), (
        "a reverted `search_keys` narrowing must NOT red while the writer "
        "JSON-quotes the producer's string"
    )
    # `journal_event.recorded_at` is bound from the producer's `ts` through
    # `COALESCE(%s::timestamptz, now())` -- a Python value the pin judges, and a
    # `ts` Postgres cannot parse refuses the whole statement.
    judged, _expressions = _enumeration()
    assert ("journal_event", "recorded_at") in {
        (table, column) for table, column, _value in judged
    }, "the journal's `recorded_at` is not judged -- a bad `ts` would go unseen"
    assert not _accepts("timestamptz", "T")
    assert _accepts("timestamptz", "2026-11-06T00:00:00Z")
    # And the `dict`/`list` arm, unchanged by #9548.
    assert _accepts("jsonb", rp._jsonb_or_scalar("props", {"a": 1}))
    # The refusal class is the TYPED parameter OID: an int/float/bool carries a
    # numeric/bool OID and there is no such cast to `jsonb` (#9264's 42804) —
    # while an untyped `'3'` literal IS coerced by an assigned `integer` column,
    # so the predicate must not claim a refusal that does not happen.
    assert not _accepts("jsonb", 3)
    assert not _accepts("jsonb", 3.0)
    assert not _accepts("jsonb", True)
    assert _accepts("integer", 3), "an integral float is an assignment cast"
    assert _accepts("integer", 3.0), "float8 → int4 is an assignment cast"
    assert _accepts("integer", "3"), "an untyped literal is coerced"


def _bound_value_for(record: dict[str, Any], table: str, column: str) -> Any:
    """The value the WRITER binds to `table.column` when replaying `record`.

    A one-record replay, so an arm reads the SAME path the enumeration reads
    (`replay_plan`) instead of re-deriving the value beside it — including the
    fallback: a statement whose builder declines to attribute its columns
    (`param_columns == ()`) is paired from the STATEMENT TEXT by `_bindings`,
    exactly as `_enumeration` does, so this helper cannot false-red on a writer
    refactor that only changes which derivation is available.
    """
    for statement in rp.replay_plan([record], org_id="o", graph_id="g"):
        if f"INSERT INTO public.{table} " not in statement.sql:
            continue
        columns = statement.param_columns
        if columns:
            if column in columns:
                return statement.params[columns.index(column)]
            continue
        params = list(statement.params)
        offset = 0
        for bound_table, bound_column, item in _bindings(statement.sql):
            wanted = item.count("%s")
            chunk = params[offset:offset + wanted]
            offset += wanted
            if bound_table == table and bound_column == column and chunk:
                return chunk[0]
    raise AssertionError(
        f"replaying {record.get('type')!r} wrote no {table}.{column} — the arm "
        "has lost its subject"
    )


def test_the_RAW_array_form_of_search_keys_is_bound_as_the_flat_string():
    """The `search_keys` arm, on the shape the boundary rule exists to flatten.

    ⚠️ WHY AN ARRAY AND NOT A STRING. A corpus carrying only the flattened
    string cannot see `record_projection._record_column_value`'s flatten rule go
    away: the rule is skipped for a `str`, so deleting it leaves every assertion
    green while a raw snapshot's array reaches the column as
    `_jsonb_or_scalar`'s JSON text (`'["err4032", "release", "gate"]'`) —
    which `text` ACCEPTS, so no row is dropped and the value is simply the
    SECOND representation of the datum #10620 exists to remove (the graph's
    fulltext index matches the flat string, never the array). Measured at
    `090c81a59f`: removing that arm left this file 11/11 GREEN (#11075).
    """
    sent = _bound_value_for(RAW_SEARCH_KEYS_RECORD, "point", "search_keys")
    expected = " ".join(RAW_SEARCH_KEYS)
    # ⚠️ The arm pins its OWN INPUT first. A fixture that degraded to the
    # already-flattened string would satisfy every assertion below even with the
    # flatten rule deleted (measured: `sent == expected`, the population
    # assertion true, `_mismatches == []` — the exact regression this arm exists
    # to catch, GREEN). The subject must be the raw shape or the arm is vacuous.
    raw_form = RAW_SEARCH_KEYS_RECORD["point"]["searchKeys"]
    assert not isinstance(raw_form, str) and list(raw_form) == list(
        RAW_SEARCH_KEYS), (
        "the raw-array arm's own fixture is not an ARRAY any more — the flatten "
        f"rule is then skipped and this arm pins nothing: {raw_form!r}"
    )
    assert sent == expected, (
        "the raw ARRAY form of `search_keys` must be bound as the graph's flat "
        f"space-joined string ({expected!r}); the writer bound "
        f"{type(sent).__name__} {sent!r}. The column is `text` and it accepts a "
        "JSON array's text, so this is the #10620 second-representation class — "
        "the row is written and the VALUE is wrong."
    )
    # …and the pin's own population carries it, so this is the declared-type
    # gate judging the value rather than an arm standing beside it.
    judged, _expressions = _enumeration()
    assert expected in [value for table, column, value in judged
                        if (table, column) == ("point", "search_keys")], (
        "the raw-array record is not in the JUDGED population — the declared-"
        "type gate says nothing about the shape the flatten rule governs"
    )


def test_the_narrative_arm_reds_when_its_column_cannot_hold_the_count(tmp_path):
    """The `capture_redactions` arm, on the column the camelCase corpus missed.

    The #9264 carrier binds `capture_redactions` to TWO columns —
    `public.session.capture_redactions` and `public.session_narrative.
    capture_redactions` — and this arm proves the pin judges the second one. It
    rewrites the NARRATIVE column's declared type to one the integer count
    cannot be coerced into (`boolean` is inside the vocabulary, so the column is
    not skipped): every `SessionRecorded` would then refuse its narrative row
    (42804, dropped) while the `session` row lands.

    ⚠️ Measured at `090c81a59f`: this exact mutant left the file 11/11 GREEN,
    because the corpus spelled the count `captureRedactions` — camelCase, which
    binds the `session` column only — and `session_narrative.capture_redactions`
    was listed in `NOT_BOUND_BY_A_PYTHON_VALUE`, an exemption that is simply
    false for the producer's own spelling (#11075).
    """
    copy = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS, copy)
    target = copy / "20261023000001_record_session_narrative.sql"
    text = target.read_text(encoding="utf-8")
    # The WHOLE column definition is rewritten, not just the type token: the
    # landed definition carries `CHECK (capture_redactions IS NULL OR
    # capture_redactions >= 0)`, and `boolean >= 0` has no operator, so a
    # type-token-only rewrite describes a schema Postgres would refuse to CREATE
    # — the arm would then pin a column that could never exist (#11075 review).
    mutated, replaced = re.subn(
        r"\n\s+capture_redactions integer CHECK \([^;]*?\),\n",
        "\n    capture_redactions boolean,\n",
        text,
    )
    assert replaced == 1, "the fixture no longer carries the narrative column"
    assert "capture_redactions boolean," in mutated
    assert "CHECK (capture_redactions" not in mutated, (
        "the mutant kept the landed CHECK over the column — that definition is "
        "not a schema Postgres could create, so it would never refuse a row"
    )
    target.write_text(mutated, encoding="utf-8")
    mutated_types = rp.column_types(copy)
    assert mutated_types["session_narrative"]["capture_redactions"] == "boolean", (
        "the mutation did not take"
    )
    mismatches = _mismatches(mutated_types)
    assert any(
        m.startswith("session_narrative.capture_redactions: declared 'boolean'")
        for m in mismatches
    ), (
        "the pin did NOT red on a narrative column that cannot hold the "
        "producer's count — it is vacuous for the #9264 carrier on the "
        f"narrative table. reported: {mismatches}"
    )
    # …and the LIVE tree is green on the same value for BOTH bindings, so the arm
    # discriminates on the DECLARED TYPE rather than on the corpus.
    live = [m for m in _mismatches(rp.column_types())
            if m.startswith(("session.capture_redactions: ",
                             "session_narrative.capture_redactions: "))]
    assert live == [], live


def test_the_scalar_arms_are_pinned_in_BOTH_directions():
    """Every scalar arm is asserted where it lives, not only in a review report.

    The widened vocabulary is what makes `uuid`/`date`/`smallint` judgeable at
    all, so these arms greet the first column of those types. A fail-open arm
    certifies a row Postgres drops (the incident class); an over-strict one
    false-reds a correct tree, whose obvious repair is the exemption this file
    exists to make unreachable. Both directions, for each arm.
    """
    from datetime import date, datetime
    from decimal import Decimal
    from uuid import UUID

    # uuid — the driver's native object, and the three spellings `uuid_in` takes.
    assert _accepts("uuid", UUID("123e4567-e89b-12d3-a456-426614174000"))
    for spelling in ("123e4567-e89b-12d3-a456-426614174000",
                     "123e4567e89b12d3a456426614174000",
                     "{123e4567-e89b-12d3-a456-426614174000}"):
        assert _accepts("uuid", spelling), spelling
    assert not _accepts("uuid", "zzz")

    # date — `date_in`'s forms are accepted (a timestamp is truncated), an
    # impossible day and the ISO-WEEK forms it refuses are not.
    assert _accepts("date", date(2026, 2, 28))
    assert _accepts("date", datetime(2026, 2, 28, 10, 0))
    for spelling in ("2026-02-28", "20260228", "2026/02/28",
                     "2026-02-28 10:00:00", "2026-02-28T10:00:00Z",
                     "2026-02-28 10:00:00.123", "2026-059"):
        assert _accepts("date", spelling), spelling
    for refused in ("2026-02-30", "2026-13-01", "2026-W05-1", "2026W051",
                    "garbage"):
        assert not _accepts("date", refused), refused

    # integer — the assignment cast rounds, but NaN/±Inf and OUT OF RANGE are
    # `22003`, in every numeric shape.
    assert _accepts("integer", 3)
    assert _accepts("integer", 3.5)
    assert _accepts("integer", Decimal("3"))
    assert _accepts("integer", "3")
    for refused in (True, 3.5e100, float("nan"), float("inf"), 2 ** 31,
                    Decimal("1e400")):
        assert not _accepts("integer", refused), refused
    assert not _accepts("smallint", 2 ** 15)
    assert _accepts("bigint", 2 ** 31)

    # jsonb — a string is PARSED, a typed scalar is refused (both incidents).
    assert _accepts("jsonb", '{"a": 1}')
    assert _accepts("jsonb", {"a": 1})
    for refused in ("the session capture redactions", 3, 3.0, True):
        assert not _accepts("jsonb", refused), refused


def test_a_column_of_an_unknown_type_is_not_silently_skipped():
    """The vocabulary widening, asserted from the outside.

    `_DECLARED_TYPE_ALTERNATION` is the ONE list every reader matches through. A
    type missing from it is skipped by `column_types()` — the column joins the
    schema outside every pin with nothing red — so the vocabulary must NAME the
    types PostgreSQL's record schema actually uses and refuses to match a bare
    unknown word.
    """
    for named in ("numeric", "uuid", "date", "smallint", "real", "json",
                  "varchar", "character varying", "timestamp",
                  "timestamp with time zone", "bytea", "jsonb", "text", "integer"):
        assert re.fullmatch(rp._DECLARED_TYPE_ALTERNATION, named), (
            f"{named!r} is outside the declared-type vocabulary, so a column "
            "of that type is invisible to every reader"
        )
    for unknown in ("geography", "citext", "int4range"):
        assert not re.fullmatch(rp._DECLARED_TYPE_ALTERNATION, unknown)
    # The array suffix is part of a column's declared TYPE (the three readers
    # append it), so `text[]` must be readable as an ARRAY, not as `text`.
    assert rp._COLUMN_TYPE_RE.search("    tags text[] NOT NULL,").group(3) == "text[]"
