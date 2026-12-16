#!/usr/bin/env python3
"""`#15738` — re-embed the RECORD rows a cold write stored WITHOUT a vector.

THE GAP THIS CLOSES
===================

`#13229` made a live write return instead of blocking on a 13.5 s cold model load
(p95 **20,414 ms → 268 ms**, `#13224`), so a DERIVED-entity row can be stored, be
visible to every reader, and be **invisible to the dense leg** until it is re-encoded.
`monitoring.metrics()["derived_embed_declines"]` counts the omission on TWO legs whose
repairs differ (`#13417`), and only one of them had an operator CLI:

  * ``graph_fold``  — the vector is missing from the GRAPH node; repaired by
    ``graph-scripts/backfill_embeddings.py`` (it reads nodes and encodes);
  * ``record_derivation`` — the vector is missing from the RECORD row
    (``public.{object,subject,event,source}.embedding IS NULL``, written by
    ``record_writer.derived_embedding_columns``, `#13220`), and the graph backfill
    reads NODES, so it reports zero residual over this population and repairs none
    of it. `STORAGE-ARCHITECTURE.md` §17.2 recorded the consequence verbatim: this
    leg had **no operator CLI**, so an operator reading the counter non-zero had
    nothing to run. This file is that CLI.

⛔ AND IT IS NOT `tools/entity_vector_backfill.py` (`#13685`). That tool **COPIES** a
vector the graph already holds, with zero model calls. Its repair cannot reach a row
where BOTH legs declined — and it cannot reach one where the graph-side vector was
retired (`#13629`) — because there is no vector anywhere to copy. This tool makes the
model call. Two different repairs, two instruments; the boundary is the same one
`entity_vector_backfill`'s own docstring draws, from the other side.

HOW THE VECTOR IS DERIVED — ONE RULE, NO SECOND COPY
====================================================

The text a repair encodes is composed by the SAME seam the LIVE write uses, because a
second composition is the §12.2a "second rule set" defect and would give one row two
vectors depending on which route repaired it. Concretely, per row this tool:

  1. builds the JOURNAL RECORD a live write of that row would have carried (the row's
     own columns are the record's columns — `record_projection._split_properties`
     maps a payload key to its column through `snake()`), and
  2. hands it to `record_writer.derived_embedding_columns`, which is the live write's
     OWN derivation and applies every refusal arm it applies there — a session
     `:Source`, a `meeting` event, a `:Source` that states no text, blank text, a
     non-string part, the `#5008` embed gate.

That second point is the load-bearing one. A row can be NULL for a DESIGN reason and
not only from a cold window, and this tool must not invent the vector the design says
does not exist: writing a topic-lexicon vector onto a session `:Source` (the text
`STORAGE §9.4` forbids), or a junk vector onto a `meeting` event (the cycle-16
suppression), would be a WRITE this tool caused and no route could undo. The arms are
therefore the live write's, read from the live write's function rather than restated
here.

⚠️ `_session_source_skip` CLASSIFIES ON TWO IDENTITY ARMS, AND BOTH NEED A KEY THE
RECORD LINE CARRIES — so a surface that reads one column and forwards one journal key
can silently disable an arm. `cache_projection.is_episodic_source_node` fires on a
`session:` url prefix OR on `sourceKind == "agentSession"` over a NON-URL, and a
legacy `agentSession` `:Source` (bare-filename url, no prefix —
`session_source_migration._LEGACY_CANDIDATES`, a population its own header says
"survives indefinitely") is episodic by the SECOND arm ONLY. The `source` surface
therefore reads `source_kind` and forwards it as `sourceKind`, the spelling the live
`SourceCreated` uses (`sdk.py`'s agent-session door), so the arm fires here exactly as
it does live. A repair that forwarded `url`/`id` and dropped the kind would encode the
narrative text onto those rows, count them `filled`, and remove them from the
`embedding IS NULL` population — self-hiding, on a route no `--force-re-embed`
(out of scope, `#13451`) could revisit.

⛔ ONE ARM IS NOT OBSERVABLE FROM A ROW AT ALL, and it is a DEFAULT SKIP because of
that: `DocumentCreated`'s `suppress_embedding` (`record_writer.derived_embedding_columns`,
epic #900 T3) is dropped by `record_projection`'s mutation `drop` set — it rides the
event and "must never persist as node props" — so it has no column, and a suppressed
document is byte-identical in the table to a genuinely cold-declined one. It is also
NOT a rare population: `sdk._doc_write` (the #900 index path) and the MCP
`add_document` door both write `suppress_embedding: True`, so most document rows in a
real tenant are there.

⛔ AND `suppress_embedding` IS A STOP, NOT A DEFERRAL — the reading that would have
made filling it safe. `projection/entities.py` computes
`_text_ready = bool(not ev.get("suppress_embedding") and st and st.strip())` and
encodes only under `if _text_ready and _derived_mirror_required("document")`, so the
GRAPH never gets a vector for such a document — not now, not later. Filling the record
row for it would therefore pay one model call per indexed document (the exact cost the
flag exists to avoid) and leave the two stores DIVERGED, which is the opposite of a
repair.

So the tool cannot answer "is this row a designed skip?" from the row, and the safe
answer is the one that invents nothing: **document rows are SKIPPED by default**, with
the reason named and the count reported, and `--include-suppressible-documents` is the
operator's explicit assertion that this tenant's document rows are cold declines. It
cannot be armed by omission, which is the property the default needs.

⚠️ `bounded=False` IS PASSED, and that is the one difference from a live write. This
is a REBUILD-shaped caller: a repair that may DECLINE on a cold embedder would report
"nothing to do" over the rows it was invoked to fill, and two runs of one repair would
disagree. `derived_embedding.derive_row` already defaults to the same arm for the same
reason; `embeddings.encode_for_row`'s own note says a rebuild may not decline. The
bound is a TIMING policy, never a VALUE policy — both arms encode the same text through
the same seam — so a repair cannot produce a vector a live write would not have.

PREVIEW IS THE DEFAULT; `--execute` IS THE ONLY WRITER
=====================================================

There is no `--dry-run`: the ABSENCE of `--execute` is the preview, the shape
`tools/entity_vector_backfill.py` and `tools/strip_graph_entity_vectors.py` both use.
The preview issues ONE `count(*)` per table inside the tenant scope and prints the
`embedding IS NULL` population the issue asks for — no model is loaded, nothing is
written, and it is cheap enough to run before deciding anything.

`--execute` then walks each table in **restartable batches**: a batch is one
`SELECT … WHERE embedding IS NULL … ORDER BY <key> LIMIT n` whose rows are encoded,
then ONE batched `UPDATE` (with `AND embedding IS NULL` in the statement itself, so a
racing writer that filled a row is never overwritten), then a `COMMIT`. A run killed
mid-way leaves every finished batch durable and the next run resumes at the remaining
NULL rows — the population IS the cursor, because a filled row leaves it.

⛔ THE WRITE IS NULL-ONLY, IN THE STATEMENT, NOT ONLY IN THE READ. "0 regressions on
non-NULL rows" is the issue's own target, and a read-then-write window is exactly
where a non-NULL row would be clobbered; the `AND embedding IS NULL` guard is what
makes the row's existing vector unreachable from here, whatever happens between the
read and the write.

WHY `embedding_vec` IS READ, NEVER WRITTEN
==========================================

`public.<table>.embedding` is `jsonb` and `embedding_vec` is `GENERATED ALWAYS AS
(public.record_embedding_vector(embedding)) STORED` (`20261109000001`,
`20261117000001`), so this tool writes ONLY the payload and the generated column, the
HNSW index and the dense leg follow with no second step. That converter NULLs anything
that is not a 384-long all-numeric array, which is why a vector of another width is
COUNTED (`skipped:width`) instead of written: writing it would report a filled row the
dense leg still cannot see, i.e. a false green.

RETURN CODES
============

``0``  the preview ran, or `--execute` left nothing NULL (``complete``/``empty``)
``2``  refused or unreadable — a bad scope, a missing column, a store that would not
       answer. NOTHING was written on this code unless the report says otherwise.
``3``  `--execute` finished with rows still NULL (``residual``), or a batch write
       failed part-way (``write-failed``). The report names which and how much is
       durable; the run is restartable.
``1``  the command line itself is unusable — a missing `--org-id`/`--graph-id`, an unknown
       ``--label``, an out-of-range batch size. ⛔ ALL THREE LEAVE THROUGH THE REPORT
       (``outcome: "usage"``, exit 1), never through argparse's own ``error()``: argparse
       exits **2**, which is this tool's refused/unreadable code, so an operator gating a
       pipeline could not tell a bad flag from a store that would not answer. The one
       residue is an argument argparse cannot PARSE at all (a non-numeric
       ``--batch-size``), which still exits 2 before any report exists.

A residual is not always a defect: a table whose remaining rows are the DESIGNED
skips the report prints by reason (a `meeting` event, a session `:Source`, a `:Source`
with no `_searchText` — `#13474`) cannot be filled by any route, and exiting 3 is how
this tool says "these rows are still invisible to the dense leg" rather than claiming a
repair it did not make. The counter `derived_embed_declines` is an UPPER BOUND on rows
the dense leg lost (`#13417`), and this report is exact about what is left.

Usage:
    uv run python tools/record_vector_backfill.py \\
        --org-id ORG --graph-id GRAPH [--label object,subject,event,source] \\
        [--record-dsn DSN] [--batch-size 50] [--limit N] [--json] \\
        [--include-suppressible-documents]
    uv run python tools/record_vector_backfill.py … --execute

The DSN defaults to `TORTOISE_RECORD_DSN` — the ONE arming surface
(`tortoise.record_writer.RECORD_DSN_ENV`), resolved by the record's own resolver so
this tool cannot drift from the writer's notion of "armed".

Requires the `postgres` extra (`psycopg2`) to reach the record and the `embeddings`
extra for the model: `uv sync --extra embeddings --extra postgres`.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter BEFORE the imports below — a module-level
# 3.12-only import would fail first, and the operator would get an unattributed
# traceback instead of this sentence (the `tools/` entry-point contract;
# `tests/test_entry_point_python_guard.py` pins it for the corpus). This file has a
# concrete instance of the hazard: `from datetime import UTC, datetime` is 3.11+.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/record_vector_backfill.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/record_vector_backfill.py`"
    )

import argparse
import contextlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

#: The width `public.record_embedding_vector(jsonb)` keeps — declared by the SQL
#: itself (`20261109000001_record_embedding_vector.sql`: `RETURNS public.vector(384)`,
#: and both `ADD COLUMN`s are `vector(384)`), NOT by the model. A vector of another
#: width is stored in `embedding` and NULLed out of the generated `embedding_vec`, i.e.
#: present-but-unindexed, which for a REPAIR is indistinguishable from not having run.
#: `tools/entity_vector_backfill._RECORD_WIDTH` is the sibling spelling of the same
#: fact for the copy-only tool; the authority in both cases is the migration.
RECORD_VECTOR_WIDTH = 384

#: Rows encoded per batch, and the most one batch may take. A batch is ONE `UPDATE`
#: whose cost includes the HNSW insert per row, and it is also the amount of work a
#: killed run loses — so the default is small enough that a re-run is cheap and large
#: enough that the per-batch `COMMIT` is not the dominant cost. The ceiling is not a
#: taste: `--batch-size` also bounds the `IN`-style read, and a single statement whose
#: parameter array runs to five digits is the same shape `RESULTSET_SIZE` truncates
#: silently on the graph side. 1000 x 384 floats is ~4 MB of payload, well inside both.
DEFAULT_BATCH = 50
MAX_BATCH = 1000

#: The report's ``outcome`` values — a CLOSED set, so a caller branches on the value
#: instead of inferring the run's state from which keys happen to be present (the
#: `tools/entity_vector_backfill.REPORT_OUTCOMES` rule, which exists because the
#: alternative is a consumer guessing).
#:
#: ``preview`` the counts a preview measured, nothing written · ``complete`` execution
#: filled the last repairable row · ``empty`` there was nothing NULL to begin with ·
#: ``residual`` execution finished and rows are still NULL (``remaining``) · ``failed``
#: a side could not be read, or (``write-failed``) a batch write failed part-way ·
#: ``usage`` the command line was unusable.
REPORT_OUTCOMES = (
    "preview",
    "complete",
    "empty",
    "residual",
    "failed",
    "write-failed",
    "usage",
)


@dataclass(frozen=True)
class Surface:
    """One record table this tool repairs, and how a ROW becomes a journal record.

    ``columns`` is what a batch READS. Every surface carries ``node_key`` because that
    is the column this tool ADDRESSES a row by — the record's own PRIMARY KEY part,
    never a contract alias (`id`/`name`/`url`/`event_id` are pinned equal to it by the
    schema's `chk_*_node_key_is_contract_key`, but a tool that addressed by the alias
    would be reading a value it could not also use as the keyset cursor).

    ``payload`` is the whole bridge between the two stores, and it is per-table rather
    than generic on purpose: the journal's key for an event's kind is ``eventKind``
    while the column is ``event_kind`` (`record_projection._split_properties` calls
    ``snake()``, so the mapping is a real, pinned fact), a document's text is composed
    from three columns, and a plain `:Source`'s from one. A generic
    "every-column-to-every-key" bridge would hand `compose` keys the live write never
    sends, which is how a second text rule gets in.
    """

    table: str
    label: str
    columns: tuple[str, ...]
    payload: Callable[[Mapping[str, Any]], dict[str, Any]]


def _object_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    """`ObjectRegistered` — the record's text is the carried `name` (`#7845`/`#13220`).

    No refusal arm of its own: the record's own arms for this label are "a carried
    vector" (unreachable — the row's column is NULL by the population) and "the
    composed text is blank", which `compose` applies.
    """
    return {"type": "ObjectRegistered", "name": row.get("name")}


def _subject_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    """`SubjectAdded` — same rule as the object, same arms."""
    return {"type": "SubjectAdded", "name": row.get("name")}


def _event_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    """`EventRecorded` — the live write's three parts, from the row's three columns.

    ⛔ ``eventKind`` IS THE CAMEL KEY THE JOURNAL CARRIES, and it is passed so the
    record's own `meeting` refusal arm can fire. Sending the column spelling
    (``event_kind``) instead would make `payload.get("eventKind")` miss, and a
    `meeting` event — the population the graph fold suppresses — would be encoded and
    written here: a junk vector plus an unbounded network call per meeting, the
    cycle-16 defect, reintroduced by a key name.
    """
    return {
        "type": "EventRecorded",
        "eventKind": row.get("event_kind"),
        "subject": row.get("subject"),
        "object": row.get("object"),
    }


def _source_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    """`SourceCreated` / `DocumentCreated`, decided by the row's own routing column.

    ⛔ THE DISCRIMINATOR IS ``document_kind``, and it is the SAME predicate the repo's
    other instruments use: `graph-scripts/backfill_embeddings.py` sweeps the Document
    surface as `:Source` with a non-NULL `documentKind`, and `record_writer`'s own
    session arm states that a row with `document_kind IS NULL` is the one the `source`
    dense leg serves. So one column decides both the text rule and the leg that will
    read the vector — the two cannot disagree.

    * a DOCUMENT row's text is `_build_search_text(title, summary, topics)`, because
      that is the composition `DocumentCreated` derives (`#13412` moved it onto the
      graph's own function, CALLED rather than re-implemented);
    * a plain `:Source` row's text is its ``_searchText`` — the text the row HOLDS
      (`#13418`) — passed with ``url``/``id`` so the record's session-`:Source`
      refusal arm can classify it. `url` is NOT NULL on this table by constraint, and
      `_session_source_skip` resolves `url` (then `id`), so the classification is the
      live write's own rather than a second predicate here.
      ⛔ ``sourceKind`` IS PASSED TOO, and it is not decoration: that predicate has TWO
      identity arms, and a legacy `agentSession` `:Source` (a bare-filename url, no
      `session:` prefix) matches on the KIND alone. Forwarding `url`/`id` and dropping
      the kind disables that arm, which would encode the S1 narrative onto exactly the
      rows `STORAGE §9.4` forbids — and count them `filled` while doing it.

    ⚠️ A plain source whose `_search_text` is NULL derives NOTHING and is reported as
    the record's own skip reason. That is `#13474`'s text-carrier gap, not a vector
    rule: the row holds no text for a vector to describe and inventing one from
    `title` would rewrite a document row's vector with the plain-source composition
    (`_source_embedding_parts`' reviewed-regression paragraph).
    """
    if row.get("document_kind") is not None:
        return {
            "type": "DocumentCreated",
            "title": row.get("title") or "",
            "summary": row.get("summary"),
            "topics": row.get("topics"),
        }
    return {
        "type": "SourceCreated",
        "_searchText": row.get("_search_text"),
        "url": row.get("url"),
        "id": row.get("id"),
        # The live `SourceCreated` for an agent session carries this key (`sdk.py`), and
        # `_session_source_skip`'s second identity arm reads it. Omitting it here is not
        # a narrower payload: it makes `is_episodic_source_node` answer False for a
        # legacy `agentSession` `:Source`, i.e. it turns a design refusal into a write.
        "sourceKind": row.get("source_kind"),
    }


#: The four tables `#13417` counts ``record_derivation`` declines over, in the order
#: they are reported. ⛔ FOUR, not three: `DocumentCreated` derives into
#: `public.source`, which is why the counter's own definition names four columns.
SURFACES: tuple[Surface, ...] = (
    Surface("object", "Object", ("node_key", "name"), _object_payload),
    Surface("subject", "Subject", ("node_key", "name"), _subject_payload),
    Surface("event", "Event", ("node_key", "event_kind", "subject", "object"),
            _event_payload),
    Surface("source", "Source",
            ("node_key", "url", "id", "title", "summary", "topics", "_search_text",
             "document_kind", "source_kind"),
            _source_payload),
)

SURFACES_BY_TABLE: dict[str, Surface] = {s.table: s for s in SURFACES}

#: The rows a preview counts, and the rows `--execute` walks. ⛔ `embedding IS NULL`
#: is the whole population and the whole idempotency story: a filled row leaves it, so
#: a re-run resumes, and a re-run over a finished table reads 0 and writes nothing.
_NULL_COUNT_SQL = (
    "SELECT count(*) FROM public.{table} "
    "WHERE org_id = %s AND graph_id = %s AND embedding IS NULL"
)

#: One batch's read. Keyset-ordered (`node_key` is the PRIMARY KEY's last column and
#: unique within a tenant), because a SKIPPED row stays NULL and an `ORDER BY … LIMIT`
#: without a cursor would hand back the same skips forever.
_BATCH_SQL = (
    "SELECT {columns} FROM public.{table} "
    "WHERE org_id = %s AND graph_id = %s AND embedding IS NULL AND node_key > %s "
    "ORDER BY node_key LIMIT %s"
)

#: One batch's write. ⛔ `AND t.embedding IS NULL` is the statement-level guard, not a
#: re-check of the read: it is what makes "0 regressions on non-NULL rows" true even
#: when a live write fills a row between this batch's read and this batch's UPDATE.
#: The values ride `unnest` as two parallel text arrays because they differ per row —
#: one statement per batch, not one per row.
_WRITE_SQL = (
    "UPDATE public.{table} AS t SET embedding = v.payload::jsonb "
    "FROM (SELECT k AS node_key, p AS payload "
    "      FROM unnest(%s::text[], %s::text[]) AS u(k, p)) AS v "
    "WHERE t.org_id = %s AND t.graph_id = %s AND t.node_key = v.node_key "
    "AND t.embedding IS NULL"
)

#: Is the payload the converter would index? `record_embedding_vector` requires all
#: numeric and exactly :data:`RECORD_VECTOR_WIDTH` long, and answers NULL otherwise —
#: so this predicate is the migration's rule restated in Python for the ONE decision
#: that depends on it (`skip, don't write, don't claim`).
def servable(vector: Sequence[Any]) -> bool:
    """Would `public.record_embedding_vector(jsonb)` keep this vector?"""
    if not isinstance(vector, list) or len(vector) != RECORD_VECTOR_WIDTH:
        return False
    return all(isinstance(v, (int, float)) and not isinstance(v, bool)
               for v in vector)


class Refused(Exception):
    """A precondition did not hold, or a side could not be read.

    ⛔ NOT a write failure: a refusal means nothing beyond the batches already
    committed was attempted, and the report says how much IS durable. The distinction
    is `tools/entity_vector_backfill.WriteFailed`'s, and it is kept here for the same
    reason: a refusal an operator can fix (a bad scope, a wrong DSN) and a run that
    stopped PART-WAY with durable work behind it need opposite next actions, so they
    cannot share an exit code without a human reading prose to tell them apart.
    """


class WriteFailed(Exception):
    """A batch write FAILED part-way. The batches before it are durable.

    ⛔ NOT a :class:`Refused`. This one means some rows were already repaired and
    committed, so the operator must be told exactly how much — and the seam is
    restartable (a re-run walks the remaining NULL rows), but only if the report says
    where it stopped.
    """


@dataclass
class TableReport:
    """One table's numbers, for the human render and the `--json` payload."""

    table: str
    label: str
    null: int = 0
    filled: int = 0
    raced: int = 0
    remaining: int = 0
    skipped: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "label": self.label,
            "null": self.null,
            "filled": self.filled,
            "raced": self.raced,
            "remaining": self.remaining,
            "skipped": dict(sorted(self.skipped.items())),
        }


class RecordDoor:
    """The record: one connection, one TENANT-SCOPED transaction per batch.

    ⛔ THE SCOPE IS RE-APPLIED PER BATCH. `record_projection.scope_connection`
    installs the tenant GUC transaction-locally on purpose (a session-level `SET` would
    hand the next tenant the previous scope, `#9600`) — and this tool commits per batch
    so a killed run leaves finished batches durable. Those two facts together mean the
    scope dies at each `COMMIT`, so a batch that skipped re-scoping would read/write
    with the GUC unset, where the policies treat a missing tenant as "no rows".
    """

    def __init__(self, record_dsn: str | None, org_id: str, graph_id: str) -> None:
        self.record_dsn = record_dsn
        self.org_id = org_id
        self.graph_id = graph_id
        self._conn: Any = None

    def _connection(self) -> Any:
        if self._conn is None:
            from tortoise import record_serve

            try:
                self._conn = record_serve.open_record(self.record_dsn)
            except Exception as exc:
                raise Refused(
                    "the record could not be opened "
                    f"({type(exc).__name__}: {exc}) — nothing was written") from exc
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None

    def __enter__(self) -> RecordDoor:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ── reads ──────────────────────────────────────────────────────────────
    def _scoped_cursor(self) -> Any:
        """A cursor with THIS tenant's scope installed on the open transaction.

        ⛔ RE-APPLIED PER BATCH. `record_serve.open_record` sets `statement_timeout`
        TRANSACTION-LOCALLY (`set_config(..., true)`) on purpose — the handle is pooled,
        so a session-level `SET` would outlive the read and bound the NEXT borrower — and
        this tool COMMITs once per batch (`write`), so the bound the door installed dies
        with batch 1. From batch 2 onward every `count(*)`, batch `SELECT` and `UPDATE`
        would run at the server/role default (normally no timeout), i.e. a wedged record
        would hang the repair indefinitely on exactly the leg the repair exists to run
        unattended. Re-applying the door's own ceiling keeps the bound the caller would
        have had, and it is the DOOR's constant rather than a number here so the two
        cannot drift.

        ⚠️ STATED RESIDUAL: `scope_connection` issues its two tenant-scope statements
        (a GUC `set_config` and the posture read-back) BEFORE this line, so those two run
        unbounded. They are scope PROLOGUE — neither touches a row, so the hazard this
        bound covers (a read or write that waits on a wedged store) cannot apply to them
        — and moving the bound ahead of them would mean reaching past the shared seam
        into `record_projection`'s private helper for no property a data statement does
        not already get.
        """
        from tortoise import record_projection, record_serve

        cursor = record_projection.scope_connection(self._connection(), self.org_id)
        cursor.execute("SELECT set_config('statement_timeout', %s, true)",
                       (str(record_serve.RECORD_STATEMENT_TIMEOUT_MS),))
        return cursor

    def null_count(self, table: str) -> int:
        """How many rows of ``table`` this tenant holds with no vector at all."""
        cursor = None
        try:
            cursor = self._scoped_cursor()
            cursor.execute(_NULL_COUNT_SQL.format(table=table),
                           (self.org_id, self.graph_id))
            return int(cursor.fetchone()[0])
        except Refused:
            raise
        except Exception as exc:
            raise Refused(
                f"`public.{table}` could not be counted ({type(exc).__name__}: {exc}) "
                "— an absence is NOT established, so nothing was written") from exc
        finally:
            if cursor is not None:
                with contextlib.suppress(Exception):
                    cursor.close()

    def batch(self, surface: Surface, after: str, limit: int) -> list[dict[str, Any]]:
        """One batch of NULL-vector rows, keyed ascending after ``after``."""
        cursor = None
        try:
            cursor = self._scoped_cursor()
            cursor.execute(
                _BATCH_SQL.format(table=surface.table,
                                  columns=", ".join(surface.columns)),
                (self.org_id, self.graph_id, after, limit))
            names = [d[0] for d in cursor.description]
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        except Refused:
            raise
        except Exception as exc:
            raise Refused(
                f"`public.{surface.table}` could not be read ({type(exc).__name__}: "
                f"{exc}) — nothing was written for this batch") from exc
        finally:
            if cursor is not None:
                with contextlib.suppress(Exception):
                    cursor.close()

    # ── the write ──────────────────────────────────────────────────────────
    def write(self, surface: Surface,
              values: Sequence[tuple[str, list[float]]]) -> int:
        """One batched NULL-only `UPDATE`; returns how many rows it actually touched.

        The return value is the count Postgres reports, NOT ``len(values)``: a row a
        racing writer filled between the read and this statement does not match the
        `AND embedding IS NULL` guard, so it is absent from the rowcount and the
        caller reports it as ``raced`` rather than as a fill that happened.
        """
        if not values:
            return 0
        cursor = None
        try:
            cursor = self._scoped_cursor()
            cursor.execute(
                _WRITE_SQL.format(table=surface.table),
                ([key for key, _ in values],
                 [json.dumps(vector) for _, vector in values],
                 self.org_id, self.graph_id))
            written = int(cursor.rowcount)
            self._connection().commit()
            return written
        except Refused:
            raise
        except Exception as exc:
            with contextlib.suppress(Exception):
                self._connection().rollback()
            raise WriteFailed(
                f"the `public.{surface.table}` batch write failed "
                f"({type(exc).__name__}: {exc}) — the batches committed BEFORE it are "
                "durable, this one is not, and a re-run resumes at the remaining NULL "
                "rows") from exc
        finally:
            if cursor is not None:
                with contextlib.suppress(Exception):
                    cursor.close()


def _derive(row: Mapping[str, Any], surface: Surface, *,
            include_suppressible_documents: bool = False,
            ) -> tuple[list[float] | None, str]:
    """The vector a live write of this row would have stored, and why it has none.

    ⛔ ONE RULE, THE LIVE WRITE'S. `derived_embedding_columns` composes the text through
    `derived_embedding.TEXT_PARTS_BY_RECORD_TYPE` (the table the graph fold and the
    rebuild read, `#13447`) and applies every refusal arm the live path applies, so this
    function adds no policy of its own — it maps a ROW to the record and hands it over.
    The ``bounded=False`` argument is the ONE difference and it is this caller's, not
    the seam's: a repair may not decline (`derived_embedding.derive_row` defaults to the
    same arm for the same reason).

    ⚠️ ONE EXCEPTION, and it exists because the arm is UNOBSERVABLE rather than because
    this tool wants a policy: a DOCUMENT row's `suppress_embedding` has no column (see
    the module docstring), so the derivation cannot decide it and the repair must not
    guess. Document rows are skipped with a named reason unless the operator asserts
    otherwise (`--include-suppressible-documents`).
    """
    from tortoise.record_writer import derived_embedding_columns

    if (not include_suppressible_documents
            and surface.table == "source"
            and row.get("document_kind") is not None):
        # ⛔ NOT "the derivation declined" — it was never asked. `suppress_embedding` is
        # dropped by `record_projection`'s `DocumentCreated` mutation, so a suppressed
        # document and a cold-declined one are the SAME row here; encoding it would pay a
        # model call per indexed document and write a vector the graph's own
        # `_text_ready` arm withholds forever (see the module docstring).
        return None, (
            "a DOCUMENT row: `suppress_embedding` has no column, so a designed skip "
            "(epic #900's index and MCP ingest paths set it) is indistinguishable "
            "from a cold decline — re-run with --include-suppressible-documents if "
            "this tenant's document rows are cold declines")

    payload = surface.payload(row)
    derived = derived_embedding_columns(payload, bounded=False)
    if derived.columns:
        vector = derived.columns.get("embedding")
        if not servable(vector):
            # ⛔ NOT WRITTEN AND NOT COUNTED AS FILLED. The generated column would
            # NULL it, so the row would still be invisible to the dense leg while the
            # report said "repaired" — the false green this tool's docstring names.
            return None, (f"the encoder answered a {len(vector or [])}-wide vector, "
                          f"which `public.record_embedding_vector` cannot index "
                          f"(it requires exactly {RECORD_VECTOR_WIDTH} numbers)")
        return list(vector), ""
    return None, derived.skipped or "the derivation produced no vector and no reason"


def preview(door: RecordDoor, surfaces: Sequence[Surface]) -> dict[str, Any]:
    """The `embedding IS NULL` population per table. Reads; writes nothing."""
    reports = []
    for surface in surfaces:
        report = TableReport(table=surface.table, label=surface.label)
        report.null = door.null_count(surface.table)
        reports.append(report)
    return _payload("preview", reports, org_id=door.org_id, graph_id=door.graph_id)


def execute(
    door: RecordDoor,
    surfaces: Sequence[Surface],
    *,
    batch: int,
    limit: int | None = None,
    include_suppressible_documents: bool = False,
) -> dict[str, Any]:
    """Repair the NULL-vector rows, one restartable batch at a time."""
    reports: list[TableReport] = []
    outcome = "complete"
    try:
        for surface in surfaces:
            report = TableReport(table=surface.table, label=surface.label)
            report.null = door.null_count(surface.table)
            reports.append(report)
            if not report.null:
                continue
            budget = report.null if limit is None else min(limit, report.null)
            seen = 0
            after = ""
            while seen < budget:
                page = door.batch(surface, after, min(batch, budget - seen))
                if not page:
                    break
                seen += len(page)
                after = str(page[-1]["node_key"])
                pending: list[tuple[str, list[float]]] = []
                for row in page:
                    vector, reason = _derive(
                        row, surface,
                        include_suppressible_documents=include_suppressible_documents)
                    if vector is None:
                        report.skipped[reason] = report.skipped.get(reason, 0) + 1
                        continue
                    pending.append((str(row["node_key"]), vector))
                try:
                    written = door.write(surface, pending)
                except WriteFailed as exc:
                    # The partial report is the whole point: what is durable, and what is
                    # not. `remaining` is best-effort — the store just refused a write, so
                    # a read may refuse too, and a failed count must not replace the real
                    # error with a second one.
                    with contextlib.suppress(Exception):
                        report.remaining = door.null_count(surface.table)
                    payload = _payload("write-failed", reports, org_id=door.org_id,
                                       graph_id=door.graph_id)
                    payload["error"] = str(exc)
                    return payload
                report.filled += written
                report.raced += len(pending) - written
            report.remaining = door.null_count(surface.table)
            if report.remaining:
                outcome = "residual"
    except Refused as exc:
        # ⛔ A REFUSAL IS NOT "NOTHING WAS WRITTEN" ONCE A BATCH HAS COMMITTED. `write`
        # commits per batch, so a count or a batch read that refuses at batch N leaves
        # batches 1..N-1 DURABLE. The module docstring's contract is "NOTHING was written
        # on this code unless the report says otherwise" — and `main`'s own handler, which
        # exists for a refusal raised BEFORE anything is opened, returns an EMPTY `tables`
        # list whose `totals.filled`/`remaining` are 0. Handing a mid-run refusal to that
        # handler is how a repair that filled rows reads as a no-op. Returning the PARTIAL
        # reports is the same choice the `WriteFailed` arm above makes, for the same
        # reason.
        payload = _payload("failed", reports, org_id=door.org_id,
                           graph_id=door.graph_id)
        payload["error"] = str(exc)
        return payload
    if not any(report.null for report in reports):
        outcome = "empty"
    payload = _payload(outcome, reports, org_id=door.org_id, graph_id=door.graph_id)
    return payload


def _payload(outcome: str, reports: Sequence[TableReport], *, org_id: str,
             graph_id: str) -> dict[str, Any]:
    if outcome not in REPORT_OUTCOMES:  # a bug, never an operator's problem
        raise ValueError(f"{outcome!r} is not in REPORT_OUTCOMES")
    return {
        "tool": "record_vector_backfill",
        "outcome": outcome,
        "org_id": org_id,
        "graph_id": graph_id,
        "ran_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "tables": [report.as_dict() for report in reports],
        "totals": {
            "null": sum(r.null for r in reports),
            "filled": sum(r.filled for r in reports),
            "raced": sum(r.raced for r in reports),
            "remaining": sum(r.remaining for r in reports),
        },
    }


def _render(report: Mapping[str, Any]) -> str:
    """The human render. One block per table, plus the reasons rows were left NULL."""
    lines = [
        f"record_vector_backfill — {report['outcome']}  "
        f"(org {report['org_id']} / graph {report['graph_id']})",
        "",
    ]
    width = max(len(entry["table"]) for entry in report["tables"]) if report["tables"] else 5
    header = (f"{'table'.ljust(width)}  {'null':>8}  {'filled':>8}  {'raced':>6}  "
              f"{'skipped':>8}  {'remaining':>9}")
    lines.append(header)
    lines.append("-" * len(header))
    for entry in report["tables"]:
        skipped = sum(entry["skipped"].values())
        lines.append(
            f"{entry['table'].ljust(width)}  {entry['null']:>8}  {entry['filled']:>8}  "
            f"{entry['raced']:>6}  {skipped:>8}  {entry['remaining']:>9}")
    totals = report["totals"]
    lines.append("")
    lines.append(
        f"{totals['null']} NULL-vector row(s); {totals['filled']} filled, "
        f"{totals['raced']} filled by someone else first, {totals['remaining']} still "
        f"NULL.")
    reasons = sorted({reason for entry in report["tables"]
                      for reason in entry["skipped"]})
    if reasons:
        lines.append("")
        lines.append("Rows left NULL, by the derivation's own reason:")
        for reason in reasons:
            count = sum(entry["skipped"].get(reason, 0) for entry in report["tables"])
            lines.append(f"  {count:>8}  {reason}")
    if report.get("error"):
        lines.append("")
        lines.append(f"STOPPED — {report['error']}")
    if report["outcome"] == "preview":
        lines.append("")
        lines.append("PREVIEW — nothing was written. Re-run with --execute to repair.")
    return "\n".join(lines)


def _parse_labels(value: str) -> list[Surface]:
    """`--label` as the table names the issue uses, accepting a comma list.

    ⛔ DE-DUPLICATED, order preserved. A repeat (`--label object,object`) would
    otherwise produce TWO `TableReport`s for one table, and `_payload` SUMS them — so
    `totals.null` would read double the population, which is the one number an operator
    reads before deciding to run. It is also the only number in the report that a
    malformed flag can inflate: `filled`/`remaining` are counted per walk, and the
    second pass over an already-drained table reads 0 and stops.
    """
    wanted = list(dict.fromkeys(
        part.strip() for part in value.split(",") if part.strip()))
    unknown = [name for name in wanted if name not in SURFACES_BY_TABLE]
    if unknown:
        raise argparse.ArgumentTypeError(
            f"unknown label(s) {unknown} — choose from {sorted(SURFACES_BY_TABLE)}")
    return [SURFACES_BY_TABLE[name] for name in wanted]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org-id", default=None,
                        help="the tenant whose rows are repaired (RLS scope)")
    parser.add_argument("--graph-id", default=None,
                        help="the graph whose rows are repaired (RLS scope)")
    parser.add_argument("--record-dsn", default=None,
                        help="the record DSN; defaults to TORTOISE_RECORD_DSN, the "
                             "one arming surface")
    parser.add_argument("--label", default=None,
                        help="comma list of tables to repair; default all four "
                             f"({', '.join(s.table for s in SURFACES)})")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH,
                        help=f"rows per read/UPDATE/COMMIT batch (default "
                             f"{DEFAULT_BATCH}, max {MAX_BATCH})")
    parser.add_argument("--limit", type=int, default=None,
                        help="repair at most N rows per table (a re-run resumes)")
    parser.add_argument("--execute", action="store_true",
                        help="write; WITHOUT this the run is a preview and writes "
                             "nothing")
    parser.add_argument("--include-suppressible-documents", action="store_true",
                        help="also repair DOCUMENT rows. Their `suppress_embedding` arm "
                             "has no column, so a designed skip and a cold decline are "
                             "the same row; this flag is the operator's assertion that "
                             "this tenant's document rows are cold declines. Never "
                             "armed by omission.")
    parser.add_argument("--json", action="store_true",
                        help="print the report as JSON on stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    def _usage(message: str) -> int:
        """⛔ THROUGH THE REPORT, NEVER `parser.error`. argparse exits 2, and 2 is this
        tool's refused/unreadable code — an operator gating a pipeline could not tell a
        bad flag from a store that would not answer. `--label` used to be validated in a
        `type=` callable, which is exactly the argparse path this avoids.
        """
        report = _payload("usage", [], org_id=args.org_id or "",
                          graph_id=args.graph_id or "")
        report["error"] = message
        return _emit(report, as_json=args.json, code=1)

    missing = [flag for flag, value in (("--org-id", args.org_id),
                                        ("--graph-id", args.graph_id))
               if not value]
    if missing:
        return _usage(f"{', '.join(missing)} is required — this tool repairs ONE "
                      "tenant's rows")
    try:
        # ⛔ `is None`, NOT TRUTHINESS. `--label "$TABLES"` with `TABLES` unset expands to
        # `--label ""`, which is falsy — and a truthiness test would substitute all four
        # tables for it, so the one spelling a shell produces most often would WIDEN the
        # run instead of being refused. The empty value must reach `_parse_labels` and
        # then the `not surfaces` arm below.
        surfaces = list(SURFACES) if args.label is None else _parse_labels(args.label)
    except argparse.ArgumentTypeError as exc:
        return _usage(str(exc))
    if not surfaces:
        # ⛔ A `--label` that parses to NO table (`","`, `" "`) would otherwise run over
        # an EMPTY population and report `empty` / exit 0 — "there was nothing NULL to
        # begin with" — without opening the record at all (`_connection` is lazy). A
        # pipeline gating on the exit code would read that as "the record is dense-
        # complete", which is the false green this tool exists to prevent.
        return _usage("--label selected no table — omit it to repair all four, or "
                      f"name at least one of {sorted(SURFACES_BY_TABLE)}")
    if args.batch_size < 1 or args.batch_size > MAX_BATCH:
        return _usage(f"--batch-size must be between 1 and {MAX_BATCH}")
    if args.limit is not None and args.limit < 1:
        return _usage("--limit must be at least 1")
    try:
        with RecordDoor(args.record_dsn, args.org_id, args.graph_id) as door:
            if args.execute:
                report = execute(door, surfaces, batch=args.batch_size,
                                 limit=args.limit,
                                 include_suppressible_documents=(
                                     args.include_suppressible_documents))
            else:
                report = preview(door, surfaces)
    except Refused as exc:
        report = _payload("failed", [], org_id=args.org_id, graph_id=args.graph_id)
        report["error"] = str(exc)
        return _emit(report, as_json=args.json, code=2)
    # ⛔ `failed` RESTATES CODE 2, and it is not redundant: `execute` returns that outcome
    # for a refusal raised AFTER a batch committed (its partial report is the point), so
    # it leaves through the normal path rather than this handler. Without the arm the
    # tool would EXIT 0 over a run that stopped part-way — the false green the whole
    # code contract exists to prevent.
    code = 0
    if report["outcome"] == "failed":
        code = 2
    elif report["outcome"] in ("residual", "write-failed"):
        code = 3
    return _emit(report, as_json=args.json, code=code)


def _emit(report: Mapping[str, Any], *, as_json: bool, code: int) -> int:
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_render(report))
    if report.get("error") and not as_json:
        print(f"\n{report['error']}", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
