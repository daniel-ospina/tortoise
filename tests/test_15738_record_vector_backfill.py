"""`#15738` — the RECORD-side vector backfill, and its falsifiers.

`tools/record_vector_backfill.py` re-encodes the `public.{object,subject,event,source}`
rows whose `embedding` is NULL because a bounded live write declined a cold model load
(`#13229`/`#13417`). It is the repair half of `record_derivation`, the one leg of
`derived_embed_declines` that had **no operator CLI** (`STORAGE-ARCHITECTURE.md` §17.2).

Every test below falsifies ONE load-bearing claim. The claims the issue itself names are
marked ⛔:

| test | claim it falsifies | it goes RED when … |
|---|---|---|
| `test_preview_counts_the_population_and_writes_nothing` | preview is the default and it only reads | the preview writes, or it needs a model to answer |
| ⛔ `test_execute_fills_the_null_rows_and_never_touches_a_vector` | NULL-only, in the STATEMENT | a row that already holds a vector is rewritten |
| ⛔ `test_the_live_derivations_own_arms_keep_a_designed_skip_nil` | one derivation rule, reused | the tool encodes a `meeting` event or a session `:Source` |
| `test_a_skipped_row_does_not_stall_the_batch_walk` | restartable keyset batches | one unfillable row makes the walk re-read itself forever |
| `test_a_second_execute_is_a_no_op` | idempotent: the population is the cursor | a re-run reports work it did not do |
| `test_an_unindexable_vector_is_counted_not_written` | no false green | a vector the generated column would NULL is written and reported filled |
| `test_the_statements_carry_the_guard_and_the_tenant_scope` | the `UPDATE` really is NULL-only, and every statement is tenant-scoped | the `AND t.embedding IS NULL` guard or a scope predicate is dropped from the SQL |
| ⛔ `test_a_document_row_is_not_filled_without_an_explicit_opt_in` | the unobservable arm is a DEFAULT skip | a `DocumentCreated` row is encoded and reported filled with no opt-in |
| `test_the_door_reapplies_its_statement_bound_on_every_batch` | the per-batch bound survives the `COMMIT` | `_scoped_cursor` stops re-applying `statement_timeout`, or stops using the door's constant |
| `test_a_failed_write_reports_the_batches_it_did_commit` | `write-failed` / exit 3 | a half-written run reports `residual`/`complete`, or escapes `main` |
| `test_a_repeated_label_is_counted_once` | a repeat cannot inflate `totals.null` | `--label object,object` doubles the population |
| `test_a_refusal_after_a_committed_batch_reports_what_is_durable` | a mid-run refusal is not reported as "nothing was written" | a run that filled rows reports an empty table list |
| `test_a_bad_flag_leaves_through_the_report_not_through_argparse` | exit 1 `usage`, never argparse's 2 | a bad `--label`/missing scope exits 2 and shares the refused code, or an empty `--label` selection reports `empty` |
| `test_the_scratch_postgres_round_trip_makes_the_row_dense_searchable` | end to end on `pgvector/pgvector:pg16` | a repaired row is still invisible to the dense leg |
| `test_the_file_is_selected_by_the_ci_surface_for_its_own_diff` | the file is reachable at all (the `#10371` shape) | a `tools/`-only diff never selects this suite |

⛔ A note on what these are NOT. The end-to-end leg runs against a THROWAWAY
`pgvector/pgvector:pg16` container (a plain `postgres` image cannot carry
`20261109000001`'s `vector(384)` column) and it SKIPS — never passes — when docker or
`psycopg2` is unavailable, because a leg that silently passes on its own absence is the
class this repo files under "an absence is not a verdict". The model is never loaded by
any test: `tortoise.embeddings.compute_embedding` is the one seam the encoder calls, and
replacing it is how a deterministic vector is produced without a 13.5 s cold load.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tools import record_vector_backfill as backfill

WIDTH = backfill.RECORD_VECTOR_WIDTH


def _vec(seed: float, width: int = WIDTH) -> list[float]:
    """A deterministic vector whose DIRECTION identifies it.

    ⛔ `[seed, 1, 0, …]` rather than `[seed, 0, …]`: the dense leg scores on COSINE, so
    a family of vectors that differ only in MAGNITUDE are all similarity 1.0 to each
    other and a nearest-neighbour assertion over them would be a tie the planner may
    break either way — a test that reds on a correct vector. With a shared second
    component the similarity is monotone in the product of the first ones, so the row
    whose own text produced the probe is the unique nearest neighbour.
    """
    return [float(seed), 1.0] + [0.0] * (width - 2)


@pytest.fixture()
def model_calls(monkeypatch):
    """Install a deterministic embedder and COUNT the texts it was asked to encode.

    ⛔ The double is on `compute_embedding` — the model seam — so the real
    `encode_for_row` / `derived_embedding_columns` path still runs. Replacing
    `_derive` instead would measure a stub and prove nothing about the tool.
    """
    calls: list[str] = []
    monkeypatch.setattr(
        "tortoise.embeddings.compute_embedding",
        lambda text: calls.append(text) or _vec(0.5))
    return calls


# ── an in-process stand-in for the record ───────────────────────────────────


class FakeDoor:
    """A record whose rows are dicts, applying the SAME rules the SQL applies.

    ⛔ The point of a fake rather than a mock: `write` re-checks `embedding IS NULL`
    per row, which is the statement's own guard (`_WRITE_SQL`), so a test that fills a
    row mid-run sees the tool's `raced` accounting instead of a silent overwrite.
    `batch` implements the keyset walk (`node_key > after ORDER BY node_key LIMIT`)
    because that is what makes a SKIPPED row not stall the loop.
    """

    def __init__(self, rows: dict[str, list[dict]]) -> None:
        self.org_id = "org-15738"
        self.graph_id = "graph-15738"
        self.rows = rows
        self.writes: list[tuple[str, list[str]]] = []
        self.on_write = None  # an optional callable(rows) run before the first write

    def null_count(self, table: str) -> int:
        return sum(1 for row in self.rows.get(table, [])
                   if row.get("embedding") is None)

    # The tool opens the door as a context manager; a fake that could not be one
    # would be testing a call shape the real door does not have.
    def __enter__(self) -> FakeDoor:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def batch(self, surface, after: str, limit: int):
        population = sorted(
            (row for row in self.rows.get(surface.table, [])
             if row.get("embedding") is None and row["node_key"] > after),
            key=lambda row: row["node_key"])
        return [dict(row) for row in population[:limit]]

    def write(self, surface, values):
        if self.on_write is not None:
            hook, self.on_write = self.on_write, None
            hook(self.rows)
        written = 0
        staged = dict(values)
        for row in self.rows.get(surface.table, []):
            if row["node_key"] in staged and row.get("embedding") is None:
                row["embedding"] = staged[row["node_key"]]
                written += 1
        self.writes.append((surface.table, [key for key, _ in values]))
        return written


def _args(*extra: str) -> list[str]:
    return ["--org-id", "org-15738", "--graph-id", "graph-15738", "--json", *extra]


@pytest.fixture()
def door(monkeypatch):
    """Route the tool's `RecordDoor` at a :class:`FakeDoor` this test can inspect."""
    made: list[FakeDoor] = []

    def _factory(rows: dict[str, list[dict]]) -> FakeDoor:
        fake = FakeDoor(rows)
        made.append(fake)
        monkeypatch.setattr(
            backfill, "RecordDoor",
            lambda dsn, org, graph: fake)
        return fake

    return _factory


# ── 1. the preview ──────────────────────────────────────────────────────────


def test_preview_counts_the_population_and_writes_nothing(door, model_calls, capsys):
    """The default is a PREVIEW: `embedding IS NULL` counts per table, no model.

    ⛔ NO MODEL CALL is part of the claim, not a side effect: the preview must be cheap
    enough to run before deciding anything, and a version that encoded to answer
    "how many can be repaired" would pay a cold load for a read.
    """
    fake = door({
        "object": [{"node_key": "o-1", "name": "Acme", "embedding": None},
                   {"node_key": "o-2", "name": "Beta", "embedding": _vec(9.0)}],
        "subject": [],
        "event": [{"node_key": "e-1", "event_kind": "meeting", "subject": "s",
                   "object": "o", "embedding": None}],
        "source": [],
    })
    code = backfill.main(_args())
    report = json.loads(capsys.readouterr().out)

    assert code == 0
    assert report["outcome"] == "preview"
    counts = {entry["table"]: entry["null"] for entry in report["tables"]}
    assert counts == {"object": 1, "subject": 0, "event": 1, "source": 0}, counts
    assert model_calls == [], (
        "the PREVIEW encoded a text — the population count must not need the model")
    assert fake.writes == []
    assert all(row["embedding"] is None for row in fake.rows["object"][:1])


# ── 2. the write ────────────────────────────────────────────────────────────


def test_execute_fills_the_null_rows_and_never_touches_a_vector(door, model_calls,
                                                               capsys):
    """⛔ NULL-ONLY, and it is the STATEMENT's guard rather than the read's.

    The `o-2` row already holds a vector. `on_write` additionally fills `o-1` between
    the batch's read and its `UPDATE`, which is the racing-writer shape the
    `AND embedding IS NULL` guard exists for: the row must be reported as `raced`, not
    as a fill that happened, and its vector must be the OTHER writer's.
    """
    fake = door({
        "object": [{"node_key": "o-1", "name": "Acme", "embedding": None},
                   {"node_key": "o-2", "name": "Beta", "embedding": _vec(9.0)}],
        "subject": [{"node_key": "s-1", "name": "Alice", "embedding": None}],
        "event": [{"node_key": "e-1", "event_kind": "deploy", "subject": "Alice",
                   "object": "Acme", "embedding": None}],
        "source": [],
    })
    fake.on_write = lambda rows: rows["object"][0].__setitem__("embedding", _vec(7.0))

    code = backfill.main(_args("--execute"))
    report = json.loads(capsys.readouterr().out)

    by_table = {entry["table"]: entry for entry in report["tables"]}
    assert by_table["subject"]["filled"] == 1
    assert by_table["event"]["filled"] == 1
    assert by_table["object"]["filled"] == 0, (
        "a row another writer filled first cannot be a fill this run performed")
    assert by_table["object"]["raced"] == 1
    assert report["totals"]["remaining"] == 0
    assert code == 0 and report["outcome"] == "complete"
    # The non-NULL row's vector is byte-identical — no regression on a held vector.
    assert fake.rows["object"][1]["embedding"] == _vec(9.0)
    # And the racing writer's vector survived this tool's UPDATE.
    assert fake.rows["object"][0]["embedding"] == _vec(7.0)
    # The text the model saw is the live write's composition, per label.
    assert sorted(model_calls) == sorted(["Acme", "Alice", "Alice deploy Acme"])


# ── 3. the refusal arms are the LIVE write's ────────────────────────────────


def test_the_live_derivations_own_arms_keep_a_designed_skip_nil(door, model_calls,
                                                               capsys):
    """⛔ THE ZERO-DRIFT CLAIM: the design's own skips survive a repair.

    Three rows are NULL for reasons that are NOT a cold window, and each is a WRITE
    this tool must not make — a `meeting` event (the cycle-16 suppression), a session
    `:Source` (whose text is the S1 narrative, `STORAGE §9.4`, which the journal does
    not carry), and a plain `:Source` that states no `_searchText` (`#13474`). The
    tool reaches them through `record_writer.derived_embedding_columns`, so it inherits
    the arms instead of restating them — and ⛔ NO MODEL CALL is made for any of them,
    which is the proof that the arm fired BEFORE the encode rather than after it.

    ⛔ THE FOURTH ROW IS THE `sourceKind` ARM, and it is here because it is the one the
    tool can disable without touching the seam: `is_episodic_source_node` classifies a
    session `:Source` by a `session:` url prefix OR by `sourceKind == "agentSession"`
    over a non-URL, and a LEGACY `agentSession` `:Source` (bare-filename url, no
    prefix — `session_source_migration._LEGACY_CANDIDATES`) matches on the KIND alone.
    Its `_search_text` is deliberately non-empty: a payload that dropped `source_kind`
    would encode THAT text, write the vector, and count the row `filled` — the write
    `STORAGE §9.4` forbids, on a population whose own migration header says it survives
    indefinitely, made unreachable to any later run once the row leaves the NULL
    population.
    """
    fake = door({
        "object": [],
        "subject": [],
        "event": [{"node_key": "e-meet", "event_kind": "meeting", "subject": "a",
                   "object": "b", "embedding": None}],
        "source": [
            {"node_key": "session:abc", "url": "session:abc", "id": "abc",
             "_search_text": "topic lexicon", "document_kind": None,
             "title": None, "summary": None, "topics": None, "source_kind": None,
             "embedding": None},
            {"node_key": "https://no-text.test/x", "url": "https://no-text.test/x",
             "id": "x", "_search_text": None, "document_kind": None,
             "title": None, "summary": None, "topics": None, "source_kind": None,
             "embedding": None},
            {"node_key": "session.md", "url": "session.md", "id": "session.md",
             "_search_text": "a transcript the row does carry", "document_kind": None,
             "title": None, "summary": None, "topics": None,
             "source_kind": "agentSession", "embedding": None},
        ],
    })
    code, report = backfill.main(_args("--execute")), json.loads(capsys.readouterr().out)

    assert model_calls == [], (
        f"the repair encoded a row the live derivation REFUSES: {model_calls}")
    assert all(row["embedding"] is None for row in fake.rows["event"])
    assert all(row["embedding"] is None for row in fake.rows["source"])
    reasons = " ".join(
        f"{entry['table']}:{reason}"
        for entry in report["tables"] for reason in entry["skipped"])
    assert "meeting" in reasons, reasons
    assert "narrative" in reasons, reasons
    assert "_searchText" in reasons, reasons
    # The run is honest about the residual rather than claiming a repair it did not
    # make: four rows are still invisible to the dense leg and no route can fill them.
    assert report["totals"]["remaining"] == 4
    assert code == 3 and report["outcome"] == "residual"


# ── 4. restartability ───────────────────────────────────────────────────────


def test_a_skipped_row_does_not_stall_the_batch_walk(door, model_calls, capsys):
    """A batch walk that re-read its skips would never finish; the keyset prevents it.

    `--batch-size 1` makes every read return the earliest NULL row. With two
    unfillable rows ahead of a fillable one, only a keyset cursor (`node_key > after`)
    reaches the third row; `ORDER BY … LIMIT` alone would hand back `e-a` forever.
    """
    fake = door({
        "object": [],
        "subject": [],
        "event": [
            {"node_key": "e-a", "event_kind": "meeting", "subject": "", "object": "",
             "embedding": None},
            {"node_key": "e-b", "event_kind": "meeting", "subject": "", "object": "",
             "embedding": None},
            {"node_key": "e-c", "event_kind": "deploy", "subject": "Sv", "object": "Ob",
             "embedding": None},
        ],
        "source": [],
    })
    code, report = backfill.main(_args("--execute", "--batch-size", "1")), \
        json.loads(capsys.readouterr().out)

    by_table = {entry["table"]: entry for entry in report["tables"]}
    assert by_table["event"]["filled"] == 1
    assert report["totals"]["remaining"] == 2
    assert fake.rows["event"][2]["embedding"] is not None
    assert code == 3


def test_a_second_execute_is_a_no_op(door, model_calls, capsys):
    """Idempotent: the population IS the cursor, so a re-run finds nothing to do."""
    door({"object": [{"node_key": "o-1", "name": "Acme", "embedding": None}],
          "subject": [], "event": [], "source": []})
    first = backfill.main(_args("--execute"))
    capsys.readouterr()
    calls_after_first = list(model_calls)
    second = backfill.main(_args("--execute"))
    report = json.loads(capsys.readouterr().out)

    assert first == 0 and second == 0
    assert report["outcome"] == "empty"
    assert report["totals"]["filled"] == 0
    assert model_calls == calls_after_first, (
        "the second run encoded a row the first one had already repaired")


# ── 5. no false green ───────────────────────────────────────────────────────


def test_an_unindexable_vector_is_counted_not_written(door, monkeypatch, capsys):
    """A vector the generated column would NULL is NOT a repair.

    `public.record_embedding_vector(jsonb)` keeps only 384-long all-numeric arrays, so
    writing a short vector stores a payload whose `embedding_vec` stays NULL — the row
    remains invisible to the dense leg while the report says "filled". The tool counts
    it as a skip instead, and says why.
    """
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda text: [0.1, 0.2, 0.3])
    fake = door({"object": [{"node_key": "o-1", "name": "Acme", "embedding": None}],
                 "subject": [], "event": [], "source": []})
    code, report = backfill.main(_args("--execute")), json.loads(capsys.readouterr().out)

    assert report["totals"]["filled"] == 0
    assert fake.rows["object"][0]["embedding"] is None
    reasons = " ".join(reason for entry in report["tables"]
                       for reason in entry["skipped"])
    assert str(WIDTH) in reasons
    assert code == 3


def test_the_statements_carry_the_guard_and_the_tenant_scope():
    """The two SQL properties the fake CANNOT falsify, pinned where they actually live.

    `FakeDoor` re-implements both rules in Python, which is what makes the other tests
    cheap — and also what makes them blind to the statements: deleting the
    `AND t.embedding IS NULL` guard, or a scope predicate, from the SQL reds NOTHING in
    the fake, because the fake applies the guard itself and never reads a tenant it is
    not already given. Those two properties are the whole "0 regressions on non-NULL
    rows" and "never touch another tenant" story, so they are asserted on the SQL text
    — the same one-line pin the sibling tool carries
    (`test_13685_entity_vector_backfill.py`'s `assert "AND t.embedding IS NULL" in
    backfill._WRITE_SQL`).
    """
    # ⛔ NULL-ONLY IN THE STATEMENT: a racing writer that filled a row between this
    # batch's read and its UPDATE must not be overwritten.
    assert "AND t.embedding IS NULL" in backfill._WRITE_SQL
    # ⛔ AND EVERY statement is scoped to the tenant — the count, the batch read and the
    # write. An unscoped one reads or writes another tenant's rows.
    for name in ("_NULL_COUNT_SQL", "_BATCH_SQL", "_WRITE_SQL"):
        statement = getattr(backfill, name)
        assert "org_id = " in statement, name
        assert "graph_id = " in statement, name


def test_a_document_row_is_not_filled_without_an_explicit_opt_in(door, model_calls,
                                                                capsys):
    """⛔ THE ARM THE TABLE CANNOT SHOW: a document row is a DEFAULT skip.

    `DocumentCreated`'s `suppress_embedding` has no column (`record_projection` drops it
    from the mutation — it rides the event and must never persist as node props), so a
    designed skip and a cold decline are the SAME row here. And it is a STOP, not a
    deferral: `projection/entities.py`'s `_text_ready` withholds the GRAPH vector
    forever, so filling the record would pay one model call per indexed document — the
    cost the flag exists to avoid — and leave the two stores diverged.

    ⛔ NO MODEL CALL on the default arm is the proof the skip fires before the encode,
    not after it; and the opt-in arm is what makes this a stated residual rather than a
    capability the tool lost.
    """
    rows = {"source": [
        {"node_key": "https://docs.test/brief", "url": "https://docs.test/brief",
         "id": "doc-1", "title": "Ingested doc", "summary": "sum",
         "topics": ["a"], "_search_text": None, "document_kind": "brief",
         "source_kind": None, "embedding": None},
    ]}
    fake = door(rows)

    code, report = backfill.main(_args("--execute")), \
        json.loads(capsys.readouterr().out)
    assert model_calls == [], (
        "a DOCUMENT row was encoded with no opt-in — its suppress_embedding arm is "
        "invisible from the table, so this is the write the design refuses")
    assert fake.rows["source"][0]["embedding"] is None
    assert report["totals"]["filled"] == 0
    assert report["totals"]["remaining"] == 1 and code == 3
    reasons = " ".join(reason for entry in report["tables"]
                       for reason in entry["skipped"])
    assert "--include-suppressible-documents" in reasons, reasons

    # The operator's own assertion — the only way this population is ever repaired.
    code, report = backfill.main(
        _args("--execute", "--include-suppressible-documents")), \
        json.loads(capsys.readouterr().out)
    assert model_calls, "the opt-in did not encode the document row"
    assert fake.rows["source"][0]["embedding"] is not None
    assert report["totals"]["filled"] == 1 and code == 0


def test_the_door_reapplies_its_statement_bound_on_every_batch(monkeypatch):
    """The bound `open_record` sets DIES at this tool's per-batch `COMMIT`.

    `record_serve.open_record` sets `statement_timeout` transaction-locally (the handle
    is pooled, so a session-level `SET` would follow it to the next borrower), and this
    tool commits once per batch — so without a re-application, every statement from
    batch 2 onward runs at the server/role default, normally none. The pin is on the
    DOOR's own constant: a local copy would drift from it silently.
    """
    from tortoise import record_serve

    executed: list[tuple[str, object]] = []

    class Recorder:
        def execute(self, sql, params=None):
            executed.append((sql, params))

    door = backfill.RecordDoor(None, "org-15738", "graph-15738")
    door._conn = object()
    monkeypatch.setattr("tortoise.record_projection.scope_connection",
                        lambda conn, org: Recorder())

    door._scoped_cursor()

    bounds = [params for sql, params in executed if "statement_timeout" in sql]
    assert bounds == [(str(record_serve.RECORD_STATEMENT_TIMEOUT_MS),)], (
        f"the door did not re-apply its own statement bound: {executed}")


def test_a_bad_flag_leaves_through_the_report_not_through_argparse(capsys):
    """⛔ EXIT 1 WITH `outcome: "usage"`, not argparse's own exit 2.

    2 is this tool's refused/unreadable code (a bad scope, a store that would not
    answer), so a pipeline gating on the exit code must be able to tell "I typed the
    flag wrong" from "the record could not be read" — the distinction the tool already
    makes for `WriteFailed` vs `Refused`. `--label` in particular used to be validated
    in a `type=` callable, i.e. by argparse, which is the path this pin removes.
    """
    for argv in (["--org-id", "o", "--graph-id", "g", "--label", "bogus"],
                 # ⛔ "" is the arm a shell produces: `--label "$TABLES"` with TABLES
                 # unset. It must be REFUSED, not widened to all four tables.
                 ["--org-id", "o", "--graph-id", "g", "--label", ""],
                 ["--org-id", "o", "--graph-id", "g", "--label", " "],
                 ["--graph-id", "g"],                                  # no --org-id
                 ["--org-id", "o", "--graph-id", "g", "--batch-size", "0"],
                 ["--org-id", "o", "--graph-id", "g", "--limit", "0"]):
        code = backfill.main([*argv, "--json"])
        report = json.loads(capsys.readouterr().out)
        assert code == 1, (argv, report)
        assert report["outcome"] == "usage", (argv, report)
        assert report["error"], (argv, report)


def test_a_failed_write_reports_the_batches_it_did_commit(door, model_calls, capsys):
    """⛔ `write-failed` / EXIT 3 — the third documented code, and the one that had no pin.

    `write` commits per batch, so a batch that FAILS leaves the previous ones durable and
    the run restartable. That is a different next action from `residual` (an unfillable
    population) and from `complete` (nothing left), which is why it has its own token —
    and why an arm with no falsifier is the one whose deletion would report a
    half-written run as clean, or escape `main` (whose only handler is `except Refused`).
    """
    fake = door({"object": [{"node_key": f"o-{n}", "name": f"N{n}", "embedding": None}
                            for n in range(3)],
                 "subject": [], "event": [], "source": []})
    real_write = fake.write
    calls = {"n": 0}

    def second_write_fails(surface, values):
        calls["n"] += 1
        if calls["n"] > 1:
            raise backfill.WriteFailed("the batch write failed")
        return real_write(surface, values)

    fake.write = second_write_fails

    code, report = backfill.main(_args("--execute", "--batch-size", "1")), \
        json.loads(capsys.readouterr().out)

    assert report["outcome"] == "write-failed", report
    assert report["totals"]["filled"] == 1, (
        "the batch committed before the failure is durable and must be reported")
    assert report["error"]
    assert code == 3, "a half-written run must not exit 0"
    assert fake.rows["object"][0]["embedding"] is not None


def test_a_repeated_label_is_counted_once(door, model_calls, capsys):
    """`--label object,object` must not double `totals.null`.

    Two `TableReport`s for one table would be SUMMED by `_payload`, so the population an
    operator reads before deciding to run would read double — the one number in the
    report a malformed flag can inflate.
    """
    door({"object": [{"node_key": "o-1", "name": "Acme", "embedding": None},
                     {"node_key": "o-2", "name": "Beta", "embedding": None}],
          "subject": [], "event": [], "source": []})

    code, report = backfill.main(_args("--label", "object,object")), \
        json.loads(capsys.readouterr().out)

    assert [entry["table"] for entry in report["tables"]] == ["object"], report
    assert report["totals"]["null"] == 2, report["totals"]
    assert code == 0


def test_a_refusal_after_a_committed_batch_reports_what_is_durable(door, model_calls,
                                                                  capsys):
    """A refusal is not "nothing was written" once a batch has COMMITTED.

    `write` commits per batch, so a read that refuses at batch 2 leaves batch 1 DURABLE.
    The module docstring's contract is "NOTHING was written on this code unless the
    report says otherwise", and an empty `tables` list is the one report that cannot say
    so — it reports `filled: 0` over a run that did fill rows.
    """
    fake = door({"object": [{"node_key": f"o-{n}", "name": f"N{n}", "embedding": None}
                          for n in range(3)],
                 "subject": [], "event": [], "source": []})
    real_batch = fake.batch
    calls = {"n": 0}

    def second_read_refuses(surface, after, limit):
        calls["n"] += 1
        if calls["n"] > 1:
            raise backfill.Refused("the record went away mid-run")
        return real_batch(surface, after, limit)

    fake.batch = second_read_refuses

    code, report = backfill.main(_args("--execute", "--batch-size", "1")), \
        json.loads(capsys.readouterr().out)

    assert report["outcome"] == "failed", report
    assert report["totals"]["filled"] == 1, (
        "the durable batch is not reported — a repair that filled a row reads as a no-op")
    assert report["tables"][0]["table"] == "object"
    assert "went away mid-run" in report["error"]
    assert code == 2, "a run that stopped part-way must not be a clean exit"
    assert fake.rows["object"][0]["embedding"] is not None


# ══════════════════════════════════════════════════════════════════════════
# the end-to-end leg — a scratch pgvector container and no graph at all
# ══════════════════════════════════════════════════════════════════════════

E2E_IMAGE = "pgvector/pgvector:pg16"
E2E_PASSWORD = "backfill-15738"


def _docker_ok() -> bool:
    """Is a docker DAEMON reachable? Retried once — a busy daemon answers slowly."""
    for _attempt in range(2):
        try:
            if subprocess.run(["docker", "info"], capture_output=True,
                              timeout=90).returncode == 0:
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


@pytest.fixture(scope="module")
def scratch_record():
    """A throwaway `pgvector/pgvector:pg16` with the repo's record migrations applied.

    ⛔ `pgvector/pgvector:pg16`, NOT `postgres:16`: `20261109000001` declares
    `public.vector(384)` and a plain image cannot create the extension. ⛔ And never a
    hosted database — this is a `docker run` on an ephemeral port, removed on teardown.
    """
    try:
        import psycopg2
    except ImportError:  # pragma: no cover - env-dependent
        pytest.skip("psycopg2 is not installed (the 'postgres' extra)")
    if not _docker_ok():  # pragma: no cover - env-dependent
        pytest.skip("docker is not available — the scratch pgvector leg cannot run")

    name = f"e2e-15738-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    started = subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name,
         "-e", f"POSTGRES_PASSWORD={E2E_PASSWORD}", "-e", "POSTGRES_DB=record",
         "-p", "127.0.0.1::5432", E2E_IMAGE],
        capture_output=True, text=True)
    if started.returncode != 0:  # pragma: no cover - env-dependent
        pytest.skip(f"the scratch container could not start: {started.stderr[-400:]}")
    try:
        published = subprocess.run(["docker", "port", name, "5432/tcp"],
                                   capture_output=True, text=True).stdout.strip()
        port = published.rsplit(":", 1)[-1]
        dsn = f"postgresql://postgres:{E2E_PASSWORD}@127.0.0.1:{port}/record"
        deadline = time.time() + 120
        conn = None
        while time.time() < deadline:
            try:
                conn = psycopg2.connect(dsn)
                break
            except Exception:
                time.sleep(0.5)
        if conn is None:  # pragma: no cover - env-dependent
            pytest.skip("the scratch Postgres never accepted a connection")

        from tests.test_9078_record_written_by_production_path import (
            _app_role_dsn,
            _ensure_record_schema,
        )

        schema_conn = psycopg2.connect(dsn)
        schema_conn.autocommit = True
        try:
            _ensure_record_schema(schema_conn)
        finally:
            schema_conn.close()
        conn.close()
        yield {"dsn": dsn, "app_dsn": _app_role_dsn(dsn), "psycopg2": psycopg2}
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def _seed(psycopg2, dsn: str, org: str, graph: str) -> None:
    """One tenant with a cold-write decline on every table plus two designed skips.

    ⛔ THE KEY IS COLUMN-ACCURATE, not the pre-#9881 spelling: `node_identity`'s
    generated `key_property` maps Object/Subject/Event to **`id`** (and Source to
    `url`), and each table's `chk_*_node_key_is_contract_key` pins `node_key` equal to
    it — with `name`/`event_id` still NOT NULL as mirrored read aliases (`#15734`). A
    fixture that seeded the name as the key would be seeding a row this schema cannot
    hold, which is why the contract column and `node_key` are seeded from ONE value.
    """
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.organizations (id, name) VALUES (%s, %s) "
                        "ON CONFLICT (id) DO NOTHING", (org, org))
            cur.execute("INSERT INTO public.graphs (id, org_id, name) "
                        "VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING",
                        (graph, org, graph))
            rows = [
                ("Object", "object", "obj-acme",
                 {"name": "Acme Labs"}),
                ("Subject", "subject", "sub-alice",
                 {"name": "Alice"}),
                ("Event", "event", "evt-deploy",
                 {"event_id": "evt-deploy", "event_kind": "deploy",
                  "subject": "Alice", "object": "Acme Labs"}),
                ("Source", "source", "https://docs.test/guide",
                 {"_search_text": "Acme Labs deployment guide"}),
                # A designed skip that must SURVIVE the repair.
                ("Event", "event", "evt-meeting",
                 {"event_id": "evt-meeting", "event_kind": "meeting",
                  "subject": "Alice", "object": "Board"}),
            ]
            for label, table, key, extra in rows:
                cur.execute(
                    "INSERT INTO public.node_identity (org_id, graph_id, node_label, "
                    "node_key) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (org, graph, label, key))
                key_column, key_value = (("url", key) if table == "source"
                                         else ("id", key))
                columns = ", ".join(["org_id", "graph_id", "node_key", key_column,
                                     *extra, "embedding"])
                marks = ", ".join(["%s"] * (4 + len(extra)) + ["NULL"])
                cur.execute(
                    f"INSERT INTO public.{table} ({columns}) VALUES ({marks})",
                    (org, graph, key, key_value, *extra.values()))
            # A row that ALREADY holds a vector: the never-overwrite population.
            cur.execute(
                "INSERT INTO public.node_identity (org_id, graph_id, node_label, "
                "node_key) VALUES (%s, %s, 'Object', 'obj-held') "
                "ON CONFLICT DO NOTHING", (org, graph))
            cur.execute(
                "INSERT INTO public.object (org_id, graph_id, node_key, id, name, "
                "embedding) VALUES (%s, %s, 'obj-held', 'obj-held', 'Held Labs', "
                "%s::jsonb)", (org, graph, json.dumps(_vec(0.75))))
    finally:
        conn.close()


def _main_json(argv) -> tuple[int, dict]:
    """`main()` on the real door, with stdout captured by pytest."""
    return backfill.main([*argv, "--json"])


def test_the_scratch_postgres_round_trip_makes_the_row_dense_searchable(
        scratch_record, monkeypatch, capsys):
    """END TO END: preview → execute → the repaired row is the dense leg's first hit.

    The record is a real `pgvector/pgvector:pg16` with the repo's own migrations applied
    and the APP role (not the superuser) doing the write, so the generated
    `embedding_vec` column, the RLS tenant scope and the batched `UPDATE` all run the way
    production runs them. The issue's acceptance indicator is the last assertion: the
    repaired row is reachable through a `pgvector` cosine query, not merely non-NULL.
    """
    psycopg2 = scratch_record["psycopg2"]
    org = f"org-15738-{uuid.uuid4().hex[:8]}"
    graph = f"graph-15738-{uuid.uuid4().hex[:8]}"
    _seed(psycopg2, scratch_record["dsn"], org, graph)

    # A deterministic embedder whose vector is DISTINCT per text, so the dense query
    # below can only answer the row whose own text produced the probe vector.
    def _fake_embed(text: str) -> list[float]:
        return _vec(sum(ord(ch) for ch in text) % 97 + 1)

    monkeypatch.setattr("tortoise.embeddings.compute_embedding", _fake_embed)
    common = ["--record-dsn", scratch_record["app_dsn"], "--org-id", org,
              "--graph-id", graph]

    # ── 1. PREVIEW: four decays counted, the held vector not in the population ──
    assert _main_json(common) == 0
    report = json.loads(capsys.readouterr().out)
    counts = {entry["table"]: entry["null"] for entry in report["tables"]}
    assert counts == {"object": 1, "subject": 1, "event": 2, "source": 1}, counts

    conn = psycopg2.connect(scratch_record["dsn"])
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            for table in ("object", "subject", "event", "source"):
                cur.execute(f"SELECT count(*) FROM public.{table} WHERE org_id = %s "
                            "AND graph_id = %s AND embedding_vec IS NOT NULL",
                            (org, graph))
                # The ONE held vector is the pre-existing Object row, and nothing else
                # has a generated vector after a PREVIEW.
                assert cur.fetchone()[0] == (1 if table == "object" else 0), (
                    f"the PREVIEW wrote a generated vector on public.{table}")
    finally:
        conn.close()

    # ── 2. EXECUTE: the four decays repaired, the meeting event left alone ─────
    code = backfill.main([*common, "--execute", "--json"])
    report = json.loads(capsys.readouterr().out)
    by_table = {entry["table"]: entry for entry in report["tables"]}
    assert by_table["object"]["filled"] == 1
    assert by_table["subject"]["filled"] == 1
    assert by_table["event"]["filled"] == 1, (
        "the deploy event was not repaired")
    assert by_table["source"]["filled"] == 1
    assert report["totals"]["remaining"] == 1, (
        "the meeting event is a designed skip and must remain NULL")
    assert code == 3 and report["outcome"] == "residual"
    reasons = [reason for entry in report["tables"] for reason in entry["skipped"]]
    assert any("meeting" in reason for reason in reasons), reasons

    conn = psycopg2.connect(scratch_record["dsn"])
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            # ── the payload landed AND the generated column computed ──────────
            cur.execute(
                "SELECT node_key, embedding IS NOT NULL, embedding_vec IS NOT NULL "
                "FROM public.object WHERE org_id = %s AND graph_id = %s "
                "ORDER BY node_key", (org, graph))
            rows = dict((key, (payload, served))
                        for key, payload, served in cur.fetchall())
            assert rows["obj-acme"] == (True, True), rows
            # The pre-existing vector is BYTE-UNCHANGED: the never-overwrite arm.
            cur.execute("SELECT embedding FROM public.object WHERE org_id = %s AND "
                        "graph_id = %s AND node_key = 'obj-held'", (org, graph))
            assert cur.fetchone()[0] == _vec(0.75)
            # The designed skip is still invisible to the dense leg.
            cur.execute("SELECT embedding FROM public.event WHERE org_id = %s AND "
                        "graph_id = %s AND node_key = 'evt-meeting'", (org, graph))
            assert cur.fetchone()[0] is None

            # ── the acceptance indicator: a DENSE query answers the repaired row ─
            probe = _fake_embed("Acme Labs")
            cur.execute(
                "SELECT node_key FROM public.object WHERE org_id = %s AND "
                "graph_id = %s AND embedding_vec IS NOT NULL "
                "ORDER BY embedding_vec <=> %s::vector LIMIT 1",
                (org, graph, json.dumps(probe)))
            assert cur.fetchone()[0] == "obj-acme", (
                "the repaired row is not the dense leg's nearest neighbour for its "
                "own text — the vector did not reach the index")
    finally:
        conn.close()

    # ── 3. a SECOND execute is a no-op over the repaired population ───────────
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda text: (_ for _ in ()).throw(
                            AssertionError(f"re-encoded {text!r}")))
    assert backfill.main([*common, "--execute", "--json"]) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["totals"]["filled"] == 0
    assert all(entry["skipped"] for entry in report["tables"]
               if entry["table"] == "event"), (
        "the second run must reach the same designed skip, not encode it")


# ══════════════════════════════════════════════════════════════════════════
# the registration pin — a tools/-only diff must SELECT this file
# ══════════════════════════════════════════════════════════════════════════


def test_the_file_is_selected_by_the_ci_surface_for_its_own_diff():
    """A suite nothing selects is dead weight (`#10371`), so the row is a test.

    `tools/` is in `NON_PYTHON_PREFIXES`, so a tools-only diff resolves NO surface of
    its own — the file is reachable only through the `core` registration this PR adds,
    and the `durations` row is the `#3400/#4348` entry rule for a PR-ADDED file.
    """
    from tools import ci_selection as cs

    name = "test_15738_record_vector_backfill.py"
    manifest = cs.load_manifest()
    selected = cs.select(["tools/record_vector_backfill.py"], "pull_request", manifest)
    assert name in selected["slow_selected"], (
        f"a tools/record_vector_backfill.py-only diff does not run this file: "
        f"surfaces={selected['surfaces']} slow_selected={selected['slow_selected']}")
    assert name not in cs.fast_pool(manifest), (
        "the container leg cannot live in the fast pool")
    assert name in manifest["durations"]
