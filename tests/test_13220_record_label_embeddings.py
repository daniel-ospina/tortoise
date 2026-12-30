"""#13220 — the record's own embeddings for the served labels.

WHAT THIS PINS, and each assertion is a property rather than a restatement of the
code:

1. **The schema.** `object`/`subject` carry `embedding` (bindable `jsonb`),
   `embedding_vec` (`vector`, GENERATED) and an HNSW index — parsed out of
   `supabase/migrations/` by the record's OWN readers (`table_columns`,
   `column_types`), not by a second regex written here.
2. **The writer.** `record_writer.derived_embedding_columns` derives the vector
   for `object`/`subject`/`event`/`document`/`source` from the SAME text the
   GRAPH fold composes, and derives NOTHING where the graph derives nothing (a
   `meeting` event, a suppressed document, a carried vector the graph honours, a
   session `:Source` whose text is the §9.4 narrative). ⚠️ A plain `:Source` NOW
   derives one: `#13418` added the `SourceCreated` rule and `#13412` moved the
   document's text onto the graph's `_build_search_text` — the per-label detail
   and the byte-parity pins live in
   `tests/test_13418_source_and_document_derivation.py`.
3. **The carrier rule.** The derived value lands in the record's COLUMN and never
   in `public.journal_event.payload` — the record's copy of the journal line.
4. **The rulings that are NOT spent.** The graph copy of `:Object`/`:Subject` is
   still written (2026-11-10 KEEP, #11395) and the `props` refusal still stands.
   ⚠️ The fourth member of this list USED to be "the dense leg still does NOT
   serve `object`/`subject` from the record" — `#13422` landed that read half
   (with the `#689` cage paid from the record's own fold), so the pin here now
   asserts the opposite and `tests/test_13422_object_subject_dense_leg.py` owns
   it.

DB-FREE: the migrations are read from disk and the plans are built without a
connection, so this rides `TORTOISE_TEST_CARVE_OUT=1`.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import tortoise.derived_embedding as derived_embedding
import tortoise.record_projection as rp
import tortoise.record_vector as rv
import tortoise.record_writer as rw

_MIGRATION = (Path(__file__).resolve().parent.parent
              / "supabase" / "migrations"
              / "20261117000001_record_object_subject_embedding.sql")


# ════════════════════════════════════════════════════════════════════════════
# 1. The schema
# ════════════════════════════════════════════════════════════════════════════


def test_the_migration_declares_the_bindable_column_and_the_generated_vector():
    """Both columns, on both tables, read by the record's own schema readers.

    ⚠️ BOTH halves matter and they are different kinds of column: `embedding` is
    BINDABLE (the writer puts a value in it) and `embedding_vec` is GENERATED
    (Postgres refuses a bind — `record_projection.GENERATED_COLUMNS`). A file
    that declared only the generated one would index nothing, and one that
    declared only the payload would index nothing either.
    """
    assert _MIGRATION.is_file(), f"{_MIGRATION.name} is missing"
    columns = rp.table_columns()
    types = rp.column_types()
    for table in ("object", "subject"):
        assert "embedding" in columns[table], (
            f"{table} carries no `embedding` column — the record cannot index a "
            "fingerprint it does not store (#13220, owner ruling 2026-11-17)")
        assert types[table]["embedding"] == "jsonb", (
            f"{table}.embedding is declared {types[table]['embedding']!r}; the "
            "one converter takes jsonb (a `vector` payload column could not hold "
            "a non-384 caller embedding)")
        assert "embedding_vec" in columns[table]
        assert types[table]["embedding_vec"] == "vector"


def test_both_hnsw_indexes_are_declared_on_the_one_converter():
    """The index names, and that the vector is GENERATED through the ONE converter."""
    text = _MIGRATION.read_text()
    for name, table in (("idx_object_embedding_vec_hnsw", "object"),
                        ("idx_subject_embedding_vec_hnsw", "subject")):
        assert re.search(
            rf"CREATE INDEX IF NOT EXISTS {name}\s+ON public\.{table} USING hnsw "
            rf"\(embedding_vec public\.vector_cosine_ops\)", text), (
            f"{name} is not declared as an hnsw/cosine index on {table} — a "
            "different opclass is a different ranking, and the graph leg it "
            "replaces scored on cosine")
    assert text.count("public.record_embedding_vector(embedding)") == 2, (
        "object/subject must reuse the #11660 converter, not declare a second one")
    assert "CREATE OR REPLACE FUNCTION" not in text, (
        "this migration must not mint a second jsonb->vector converter; "
        "`public.record_embedding_vector` is the ONE (#11642)")


def test_the_props_refusal_still_stands_after_the_column_arrives():
    """The column is the HOME; the open property tail still refuses the name.

    This is the half of §17.5 that the ruling does NOT spend: the refusal is not
    relaxed, so a payload cannot smuggle an `embedding` into `props` now that a
    column exists.

    ⛔ THE NAME IS RESOLVED TO NEITHER THE COLUMN NOR THE TAIL — it is DROPPED,
    and by the arm this PR ADDS rather than by the refusal. The order at this
    head is `GENERATED_COLUMNS` → `_BOOKKEEPING_COLUMNS` → **`DERIVED_COLUMNS`**
    → `column in cols` → `refused_here` → tail, so the `DERIVED_COLUMNS` arm
    fires first and `continue`s: a carried `embedding` never reaches the column,
    which is what makes the column's only writer the record's own derivation
    (the migration states the same rule, "a payload that NAMES `embedding` is
    DROPPED"), and the sibling
    `test_a_PAYLOAD_carried_object_embedding_is_refused` pins that half. The
    `props` CHECK is the second lock on the same door — the first being this
    projection — and the assertions below do not depend on which arm wins.
    """
    refused = rp.refused_props_names()
    assert "embedding" in refused["object"]
    assert "status" in refused["object"], (
        "`Object.status` is a projection-owned cache and keeps its ban — this "
        "change buys a column for `embedding` and nothing else")
    assert "embedding" in refused["subject"]
    assert "status" in refused["subject"]


# ════════════════════════════════════════════════════════════════════════════
# 2. The writer — the text, per label, is the GRAPH fold's text
# ════════════════════════════════════════════════════════════════════════════


class _Recorder:
    """A stand-in for the ONE embedding seam, recording what it was asked to encode."""

    def __init__(self, vector: list[float] | None = None):
        self.calls: list[tuple[str, int | None]] = []
        self.bounded: list[bool] = []
        self.scopes: list[str] = []
        self.vector = vector

    def __call__(self, content: str, expected_dim: int | None = None, *,
                 bounded: bool = False,
                 bounded_scope: str = "graph_fold"):
        # The signature is mirrored EXACTLY, on purpose (#13417): a keyword the
        # real seam gained and this stub did not would otherwise turn every test
        # in the file into "the encode raised" instead of a signature mismatch.
        self.calls.append((content, expected_dim))
        self.bounded.append(bounded)
        self.scopes.append(bounded_scope)
        if self.vector is not None:
            return list(self.vector)
        return [0.125] * 384

    @property
    def text(self) -> str:
        assert len(self.calls) == 1, f"expected ONE encode, got {self.calls}"
        return self.calls[0][0]


@pytest.fixture()
def encoder(monkeypatch):
    import tortoise.embeddings as embeddings

    recorder = _Recorder()
    monkeypatch.setattr(embeddings, "encode_for_row", recorder)
    return recorder


def test_an_object_derives_from_its_name(encoder):
    out = rw.derived_embedding_columns(
        {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"})
    assert encoder.text == "Acme Corp"
    assert set(out.columns) == {"embedding"}
    assert out.columns["embedding"] == [0.125] * 384


def test_a_subject_derives_from_its_name(encoder):
    rw.derived_embedding_columns(
        {"type": "SubjectAdded", "id": "sub-1", "name": "Daniel"})
    assert encoder.text == "Daniel"


def test_an_event_derives_from_subject_kind_and_object(encoder):
    """The graph's own composition, in its own order (`_upsert_event`)."""
    rw.derived_embedding_columns({
        "type": "EventRecorded", "eventId": "e1",
        "subject": "Daniel", "eventKind": "met", "object": "Acme Corp",
    })
    assert encoder.text == "Daniel met Acme Corp"


def test_a_mined_event_derives_from_its_NESTED_carrier(encoder):
    """`ConversationMiner` nests under `event`; the fold reads `event.get("event", event)`."""
    rw.derived_embedding_columns({
        "type": "EventRecorded",
        "event": {"eventId": "e1", "subject": "A", "eventKind": "b",
                  "object": "C"},
    })
    assert encoder.text == "A b C"


def test_a_document_derives_from_the_graphs_search_text_here_too(encoder):
    """`title + summary + topics` — the graph's `_searchText`, not `title + content`.

    ⛔ THIS TEST PINNED THE OLD FOLD AND WAS REVERSED BY `#13412` (see
    `tests/test_13418_source_and_document_derivation.py`, which owns the parity
    proof — including the pin that the record CALLS
    `projection.entities._build_search_text` instead of re-implementing it).
    `content` is not a graph property post-D10 (`_DOC_RETIRED_KEYS`) and #8419/
    PR #13290 stopped the graph embedding it, so a record vector computed from it
    encoded text the node never holds.
    """
    rw.derived_embedding_columns({
        "type": "DocumentCreated", "url": "https://example.com/a",
        "title": "Q3 pricing", "summary": "the memo", "topics": ["q3"],
        # ⛔ DISTINCT from `summary` on purpose (review of #13473, verified): when
        # `content` repeated the summary, an absence assertion could not tell a
        # `content` leak from the summary's own text — it read as a
        # content-exclusion proof while proving nothing.
        "content": "the long body text",
    })
    assert encoder.text == "Q3 pricing the memo q3"
    assert "body" not in encoder.text, (
        "`content` reached the record's vector — the graph stopped embedding it in "
        "#8419 and it is not a graph property post-D10")


# ════════════════════════════════════════════════════════════════════════════
# 3. The writer — where the graph derives NOTHING, the record derives nothing
# ════════════════════════════════════════════════════════════════════════════


def test_the_record_leg_declares_its_OWN_scope_not_the_graph_fold(encoder):
    """#13417: the counter's label is the CALLER's fact, and the seam cannot infer it.

    `record_writer` and the graph fold both reach the same bounded seam; if the
    record leg kept the default scope, a record-side decline would be counted as
    `graph_fold:…` and the operator would send it to the BACKFILL, which cannot
    repair it (the repair for a record decline is a re-derivation/replay). The
    kwarg is the only thing that distinguishes them — so it is pinned here, on
    the stub that mirrors the real signature.
    """
    rw.derived_embedding_columns(
        {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"})
    assert encoder.bounded == [True], "the record leg must stay BOUNDED"
    assert encoder.scopes == ["record_derivation"], (
        f"the record leg declared scope {encoder.scopes!r} — a record-side decline "
        f"would be counted under the graph fold's label and reported as "
        f"backfill-repairable, which it is not")


def test_a_plain_source_derives_the_text_its_node_holds(encoder):
    """`SourceCreated` NOW derives — `#13418`, and the earlier arm was reasoned off a stale premise.

    This test used to assert the opposite (`a_plain_source_derives_nothing_because
    _the_graph_holds_none`) on the argument that a record vector would return
    sources the graph leg never had. That argument does not survive the recorded
    decisions: `source`/`document` are served from the RECORD
    (`record_vector.LABEL_SERVED`), the vector's home is Postgres (§14.3 V2), the
    graph must not grow a second copy (§13082's 584× RAM rule), and the owner's
    2026-11-18 ruling puts `:Event`/`:Source` on `:Object`/`:Subject`'s treatment.
    ⚠️ The GRAPH still computes no vector for a plain `:Source`
    (`_upsert_source`) — that half is unchanged and is asserted by the sibling
    test below, which reads the fold's source.

    ⛔ The byte-level parity and the skip arms (session source, carried vector)
    live in `tests/test_13418_source_and_document_derivation.py`.
    """
    out = rw.derived_embedding_columns(
        {"type": "SourceCreated", "url": "https://example.com/a",
         "title": "Acme pricing page",
         "_searchText": "acme pricing discounts renewal"})
    assert encoder.text == "acme pricing discounts renewal"
    # The vector is the ONLY column: `_search_text` is the split's already, bound
    # from this same payload key — and `title` alone would not be, which is why the
    # rule reads `_searchText` (`tests/test_13418_…`: the title-only door abstains,
    # and a `SourceCreated` cannot take a document row's vector).
    assert set(out.columns) == {"embedding"}


def test_a_meeting_event_derives_nothing(encoder):
    """`_upsert_event` suppresses it (cycle-16: no subject/object ⇒ a junk vector)."""
    out = rw.derived_embedding_columns({
        "type": "EventRecorded", "eventId": "e1", "eventKind": "meeting",
        "subject": "", "object": "",
    })
    assert out.columns == {}
    assert encoder.calls == []


def test_a_suppressed_document_derives_nothing(encoder):
    out = rw.derived_embedding_columns({
        "type": "DocumentCreated", "url": "https://example.com/a",
        "title": "t", "content": "c", "suppress_embedding": True,
    })
    assert out.columns == {}
    assert encoder.calls == []


def test_a_carried_event_vector_is_HONOURED_and_not_recomputed(encoder):
    """`_upsert_event` consumes `inner["embedding"]` when present — so must the record."""
    carried = [0.5] * 384
    out = rw.derived_embedding_columns({
        "type": "EventRecorded", "eventId": "e1", "subject": "A",
        "eventKind": "b", "object": "C", "embedding": carried,
    })
    assert out.columns == {}
    assert encoder.calls == []


def test_a_carried_object_vector_is_IGNORED_because_the_graph_ignores_it(encoder):
    """`_upsert_object` recomputes unconditionally (#7845) — so must the record.

    ⚠️ Mirroring the graph's *refusal* is the point, not a preference: if the
    record kept a carried vector the node does not have, the two stores would
    disagree about the same object with no error anywhere.
    """
    out = rw.derived_embedding_columns({
        "type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp",
        "embedding": [0.5] * 384,
    })
    assert encoder.text == "Acme Corp"
    assert out.columns["embedding"] == [0.125] * 384


def test_blank_text_derives_nothing(encoder):
    out = rw.derived_embedding_columns(
        {"type": "ObjectRegistered", "id": "obj-1", "name": "   "})
    assert out.columns == {}
    assert encoder.calls == []


def test_a_non_string_part_derives_nothing(encoder):
    """A non-string part refuses on the RECORD side; the graph fold raises.

    ⛔ Not "mirroring the graph", which an earlier cut of this docstring claimed:
    the graph's `" ".join` sits OUTSIDE its `try` (`projection/entities.py`), so
    a non-string part aborts the fold instead of swallowing the vector. The
    record is deliberately the quieter of the two — see `derived_embedding_columns`.
    """
    out = rw.derived_embedding_columns({
        "type": "EventRecorded", "eventId": "e1", "subject": ["not", "a", "str"],
        "eventKind": "met", "object": "C",
    })
    assert out.columns == {}
    assert encoder.calls == []


def test_a_FALSY_non_string_part_is_DROPPED_like_the_graph_drops_it(encoder):
    """`filter(None, …)` is the graph's predicate, so `0` is skipped, not refused.

    Pinned because the narrower `is None or value == ""` test REFUSED every
    non-string, and the graph does not: `projection/entities.py::_upsert_event`
    composes `" ".join(filter(None, [subject, eventKind, object]))`, so a falsy
    `subject=0` is dropped and `"met C"` still earns a vector on the node. Under
    the refused form the node carries `e.embedding` while the record's
    `event.embedding` stayed NULL — the #5004 divergence class this table exists
    to prevent, in the one direction a `test_a_non_string_part…` (a TRUTHY list)
    could not see.
    """
    out = rw.derived_embedding_columns({
        "type": "EventRecorded", "eventId": "e1", "subject": 0,
        "eventKind": "met", "object": "C",
    })
    assert encoder.text == "met C", (
        "a falsy part must not be joined into the text — the graph's "
        "filter(None, …) drops it")
    assert set(out.columns) == {"embedding"}


def test_an_embedder_that_answers_nothing_derives_nothing(monkeypatch):
    """The #4280 shape — an uninstalled embedder is `None`, never a junk vector."""
    import tortoise.embeddings as embeddings

    monkeypatch.setattr(embeddings, "encode_for_row", lambda c, d=None, **k: None)
    out = rw.derived_embedding_columns(
        {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"})
    assert out.columns == {}


def test_an_encode_that_raises_derives_nothing(monkeypatch):
    """Every failure is "this row has no vector", never a refused write."""
    import tortoise.embeddings as embeddings

    def _boom(content, expected_dim=None, **kwargs):
        raise RuntimeError("model exploded")

    monkeypatch.setattr(embeddings, "encode_for_row", _boom)
    out = rw.derived_embedding_columns(
        {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"})
    assert out.columns == {}


def test_the_width_is_NOT_the_encoders_business(encoder):
    """The width is the CONVERTER's, and the WAIT is bounded (`#13265` cycle-2 P1).

    Two separate claims about the one seam call, both load-bearing and both
    invisible to every other test here:

    * `expected_dim=None` — passing `required_embedding_dim` would make
      `encode_for_row` DROP a vector the graph holds whenever the store's
      embedder is not 384-wide — a second width rule in the record, which is the
      §12.2a defect this change must not create.
    * `bounded=True` — this call runs on the CALLER's thread, inside
      `write_live_record`, BEFORE any cache fold, so an unbounded wait for a cold
      embedder stalls the user's request: `get()` blocks up to
      `_LOAD_TIMEOUT_S` (90 s) and, in a warm window, on the load another thread
      is already running (measured 504 at 18.4 s, #13224/#13229). The graph's own
      folds already opt in; without this keyword the record's duplicate encode
      re-introduces the stall the graph bounded.

    The bound is safe for this column on the reasoning that makes the derived
    folds the only opt-in: the vector is a DERIVED copy of the journal payload, so
    a live decline is repairable by `replay(derived=…)`, and `_in_replay_scope()`
    suppresses the bound inside a replay window, so parity holds on both sides.
    """
    rw.derived_embedding_columns(
        {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"})
    assert encoder.calls == [("Acme Corp", None)], encoder.calls
    assert encoder.bounded == [True], (
        "the record's derivation took an UNBOUNDED embedder wait — it runs on the "
        "caller's request thread before any cache fold, so a cold embedder would "
        "stall live writes for up to `_LOAD_TIMEOUT_S` (90 s). See #13224/#13229 "
        "for the graph's own `bounded=True` opt-in and the measured 18.4 s 504")


# ════════════════════════════════════════════════════════════════════════════
# 4. The carrier rule — the derived value is a COLUMN, never the journal copy
# ════════════════════════════════════════════════════════════════════════════


def _object_plan(vector: list[float]):
    record = {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"}
    derived = {0: {"embedding": vector}}
    return record, rp.replay_plan([record], org_id="org", graph_id="g",
                                  derived=derived)


def test_the_derived_vector_lands_in_the_object_COLUMN(tmp_path):
    vector = [0.75] * 384
    _, plan = _object_plan(vector)
    upserts = [s for s in plan if s.sql.startswith("INSERT INTO public.object ")]
    assert len(upserts) == 1
    assert "embedding" in upserts[0].param_columns
    bound = upserts[0].params[upserts[0].param_columns.index("embedding")]
    # ⚠️ The column is `jsonb`, so the writer hands the driver the JSON TEXT
    # (`_jsonb_or_scalar`) rather than a Python list, which the driver would
    # adapt as a Postgres ARRAY. Asserting the encoded form is the point: a list
    # reaching this parameter is the #9548 row-drop class.
    assert isinstance(bound, str), (
        f"the {type(bound).__name__} vector was bound directly to a jsonb column")
    assert bound.startswith("[0.75, 0.75,"), bound[:40]
    assert bound.count("0.75") == 384


def test_the_journal_copy_of_the_record_is_VERBATIM():
    """⛔ The derived value must NOT enter `public.journal_event.payload`.

    That row is the record's copy of the JOURNAL line. A value the record
    invented would make a record-sourced rebuild carry a vector a JSONL rebuild
    has to derive — two rebuild routes that disagree after an embedder rotation.
    """
    record, plan = _object_plan([0.75] * 384)
    journalled = [s for s in plan
                  if s.sql.startswith("INSERT INTO public.journal_event")]
    assert journalled, "the plan carries no journal position row to check"
    blob = repr(journalled[0].params)
    assert "0.75" not in blob, (
        "the derived embedding leaked into journal_event.payload — the journal "
        "copy must stay verbatim")
    # …and the payload really is the caller's record, so the assertion above is
    # not passing over an empty statement.
    assert "Acme Corp" in blob or "obj-1" in blob
    assert record == {"type": "ObjectRegistered", "id": "obj-1",
                      "name": "Acme Corp"}, "the caller's record was mutated"


# ════════════════════════════════════════════════════════════════════════════
# 4b. The SEAM that joins the two halves — `RecordWriter.write` → `replay`
# ════════════════════════════════════════════════════════════════════════════


def test_the_live_seam_threads_the_derived_columns_into_replay(encoder, monkeypatch):
    """The join between the halves, pinned on its own (review of #13265, P2).

    ⛔ WHY THIS EXISTS SEPARATELY FROM EVERYTHING ABOVE. Every other test here
    exercises ONE half in isolation — `derived_embedding_columns(...)` called
    directly, or `replay_plan(..., derived={0: …})` fed by hand. So the three
    lines in `RecordWriter.write` that JOIN them
    (`won = derived_embedding_columns(record)` / `derived[index] = won.columns` /
    `derived=derived or None`) could be deleted with this whole file still green,
    and the outcome would be two declared, HNSW-indexed columns that nothing
    fills — the state `20261117000001` itself calls worse than an absence. This
    drives the REAL seam and spies the ONE projection call it makes, so deleting
    the join reds HERE instead of shipping silently.

    No database: the connection is the sibling seam suite's recording fake and
    `position=False`, so the byte meter (`_measure_written_bytes` skips a replay
    by its own correctness gate — metering a re-materialisation would double the
    org's figure) never reaches a driver.
    """
    from tests.test_record_writer_seam import FakeConnection

    seen: dict[str, object] = {}

    def _spy(records, conn, **kwargs):
        seen["records"] = list(records)
        seen["derived"] = kwargs.get("derived")
        # The REAL report type, not a fake: `write` reads `.events`,
        # `.statements`, `.first_seq` and `.last_seq` off it, so a stand-in here
        # would rot silently the day that contract grows a field.
        return rp.ReplayReport(events=1, statements=1, first_seq=1, last_seq=1)

    monkeypatch.setattr(rw.record_projection, "replay", _spy)
    # ⛔ TWO records, and the FIRST one derives nothing on purpose (review
    # cycle-2 P2): with a single record every index IS 0, so `derived[index] ==
    # derived[0]` and the map's KEY went unpinned — measured, mutating
    # `derived[index] = …` to `derived[0] = …` left this whole file green while
    # the real two-record plan bound the Object's fingerprint on the SOURCE row.
    # `SourceCreated` has no TEXT in this payload (a blank title), so it
    # contributes no entry and the surviving key is 1. ⚠️ A source WITH text does
    # contribute one now (#13418) — that is why this record's title is empty and
    # the assertion below is about the KEY, not about sources in general.
    rw.RecordWriter(dsn="postgresql://record/db",
                    connect=lambda _dsn: FakeConnection()).write(
        [{"type": "SourceCreated", "id": "src-1", "title": ""},
         {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"}],
        org_id="org", graph_id="g", position=False)

    assert seen["records"] == [
        {"type": "SourceCreated", "id": "src-1", "title": ""},
        {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"}], (
        "the spy did not receive the caller's records — the assertion below would "
        "pass over a call that never happened")
    derived = seen["derived"]
    assert derived is not None, (
        "the seam passed `derived=None`: `derived_embedding_columns`' result is "
        "computed and then DROPPED, so the two fingerprint columns would never "
        "be filled on the live path")
    assert set(derived) == {1}, (
        f"expected exactly the SECOND record's entry, got {sorted(derived)} — "
        "`derived[0]` would put the Object's fingerprint on the `SourceCreated` "
        "record, i.e. bind it to `public.source` instead of `public.object`")
    assert derived[1] == {"embedding": [0.125] * 384}, derived


def test_the_derived_index_join_reaches_every_record_in_a_replay_batch():
    """#13334 — `replay_plan` joins `derived` per record on BOTH of its arms.

    The sibling seam test above pins the producing side (which index gets an
    entry). This pins the consuming side: `replay_plan` looks the entry up by
    the record's OWN index — on the `allocate=True` arm and on the default
    `allocate=False` arm alike. Mutating either `.get(index)` to `.get(0)`
    leaves every other test in this file green while every record after index 0
    in a batch silently drops (or steals) its derived vector.

    One multi-record batch, distinct vectors at two indices, driven through both
    arms: the index-1 Object must bind ITS vector and the index-0 Source must
    bind ITS OWN (never the Object's). Assertions read the bound value, not SQL
    text or line numbers.
    """
    records = [
        {"type": "SourceCreated", "id": "src-1",
         "url": "https://example.com/a", "title": "a source",
         "_searchText": "a source"},
        {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"},
    ]
    derivative = {
        0: {"embedding": [0.25] * 384},
        1: {"embedding": [0.5] * 384},
    }

    def _embedding(plan, arm: str, prefix: str) -> str:
        upserts = [s for s in plan if s.sql.startswith(prefix)]
        assert len(upserts) == 1, f"[{arm}] expected one {prefix.strip()} upsert"
        assert "embedding" in upserts[0].param_columns, (
            f"[{arm}] {prefix.strip()} upsert dropped its derived embedding — "
            "`derived` was looked up under the wrong record index")
        bound = upserts[0].params[
            upserts[0].param_columns.index("embedding")]
        assert isinstance(bound, str), (
            f"[{arm}] the {type(bound).__name__} vector was bound directly "
            "to a jsonb column")
        return bound

    for allocate in (False, True):
        arm = "allocate" if allocate else "default"
        plan = rp.replay_plan(records, org_id="org", graph_id="g",
                              allocate=allocate, derived=derivative)
        source_bound = _embedding(plan, arm, "INSERT INTO public.source ")
        object_bound = _embedding(plan, arm, "INSERT INTO public.object ")
        assert object_bound.startswith("[0.5, 0.5,"), (
            f"[{arm}] the indexed record did not carry its OWN vector: "
            f"{object_bound[:40]}")
        assert source_bound.startswith("[0.25, 0.25,"), (
            f"[{arm}] the index-0 record did not carry its own vector: "
            f"{source_bound[:40]}")
        assert not source_bound.startswith("[0.5,"), (
            f"[{arm}] the index-0 record borrowed the index-1 vector")


def test_replay_forwards_the_derived_columns_to_the_PLAN(monkeypatch):
    """The junction below the live seam, which had no witness (review of #13265 P2).

    ⛔ MEASURED GAP: `replay()` forwards `derived=derived` into `replay_plan(`,
    and DELETING that kwarg reds THIS test and nothing else — every other test in
    `test_13220_record_label_embeddings.py test_record_schema_placement.py
    test_cache_projection.py test_record_projection.py` stays GREEN (the whole
    four-file set passes without the forward). The seam test spies
    `record_projection.replay` (so it stops one call short) and
    `test_the_derived_vector_lands_in_the_object_COLUMN` calls `replay_plan`
    directly — both ends pinned, the wire between them not. With that kwarg gone
    the live path binds nothing and both HNSW-indexed fingerprint columns stay
    empty while every test is green: the same class as the finding the seam test
    exists for, one call deeper.

    The spy RAISES on arrival instead of returning a plan: everything after this
    call in `replay()` needs a real connection (and, on the `allocate=True` arm,
    a live allocator — this test passes `allocate=False`, so it is the connection
    that would be needed), and the fact under test is the FORWARD, not the
    execution.
    """
    seen: dict[str, object] = {}

    class _Stop(Exception):
        """Deliberate: this asserts the call, not the execution."""

    def _spy(records, **kwargs):
        seen["records"] = list(records)
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr(rp, "replay_plan", _spy)
    derived = {0: {"embedding": [0.125] * 384}}
    with pytest.raises(_Stop):
        rp.replay(
            [{"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"}],
            None, org_id="org", graph_id="g", position=False, derived=derived)

    assert seen["records"] == [
        {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"}], (
        "the spy did not receive the caller's records — the assertion below would "
        "pass over a call that never happened")
    assert seen.get("derived") == derived, (
        "`replay()` did NOT forward `derived` to `replay_plan`: the record's "
        "derived columns are computed, handed to the seam, then dropped one call "
        "deeper, so both HNSW-indexed fingerprint columns stay empty on the live "
        f"path. Got: {seen.get('derived')!r}")


def test_a_label_with_no_rule_binds_no_embedding_column():
    """Without `derived`, the plan is byte-identical to `main`'s."""
    record = {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"}
    plan = rp.replay_plan([record], org_id="org", graph_id="g")
    upserts = [s for s in plan if s.sql.startswith("INSERT INTO public.object ")]
    assert "embedding" not in upserts[0].param_columns


def test_a_PAYLOAD_carried_object_embedding_is_refused():
    """The column exists; the payload still may not write it (#13220).

    ⛔ This is the half of §17.5 the ruling did NOT spend, and it needs a pin of
    its own because the two rules now overlap: without
    `DERIVED_COLUMNS` the column alone made an arbitrary carried
    vector storable as record AUTHORITY, which is exactly what the carve-out
    exists to prevent (and what `test_record_projection.py::test_no_derived_or_
    volatile_property_is_ever_stored` reds on). The graph fold ignores a carried
    Object vector for the same reason (`_upsert_object` recomputes from `name`).
    """
    record = {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp",
              "embedding": [0.5] * 384}
    plan = rp.replay_plan([record], org_id="org", graph_id="g")
    upserts = [s for s in plan if s.sql.startswith("INSERT INTO public.object ")]
    assert "embedding" not in upserts[0].param_columns, (
        "a payload-carried `embedding` reached the object column — a DERIVED "
        "value just became record authority (§2.4/§17.5)")
    # …and it did not slip into the props tail either, where the CHECK would
    # refuse it only at execution time.
    tail = [p for p in upserts[0].params
            if isinstance(p, str) and p.startswith("{")]
    assert not any("embedding" in t for t in tail), tail


def test_a_PAYLOAD_carried_EVENT_embedding_is_still_stored():
    """`event.embedding` is a PRIMARY property — a carried vector IS the value.

    ⚠️ The mirror of the test above, and the reason the refusal is a per-table
    map rather than a rule about the name: `_upsert_event` consumes
    `inner["embedding"]` when present, so refusing a carried event vector in the
    record would make the record POORER than the graph — Interface A's failure
    in the other direction.
    """
    carried = [0.375] * 384
    record = {"type": "EventRecorded", "eventId": "e1", "subject": "A",
              "eventKind": "b", "object": "C", "embedding": carried}
    plan = rp.replay_plan([record], org_id="org", graph_id="g")
    upserts = [s for s in plan if s.sql.startswith("INSERT INTO public.event ")]
    assert "embedding" in upserts[0].param_columns
    bound = upserts[0].params[upserts[0].param_columns.index("embedding")]
    assert isinstance(bound, str) and bound.startswith("[0.375")


# ════════════════════════════════════════════════════════════════════════════
# 5. The rulings this change does NOT spend
# ════════════════════════════════════════════════════════════════════════════


def test_object_and_subject_ARE_record_served_once_the_cage_is_paid():
    """⛔ THE READ HALF, LANDED (#13422) — this pin used to assert the opposite.

    `search_engine._STATUS_FILTERED_LABELS` is ``("Point", "Object", "Subject")``
    and `record_vector._status_predicates` applies that exclusion on the record
    leg "because the graph branches do". The record has no `status` COLUMN for
    these two labels (`OpDispatch.never_store`, §2.6; `chk_object_props_no_derived`
    refuses the props tail) — but the cage does not need a column: the record's
    own journal fold (`cache_projection.apply_event_stream_folds`, replayed over
    `public.journal_event`) expresses all four terminal words, and
    `record_vector._folded_terminal_keys` reads it. So the labels are SERVED and
    the cage is applied from the fold rather than from SQL.

    ⚠️ THE COLUMN IS STILL THE WRITE HALF and this file keeps pinning it; what
    moved is only the claim that the column's existence did not make the label
    servable. `tests/test_13422_object_subject_dense_leg.py` pins the cage's
    structure, and the live arm is in `tests/test_11642_vector_move_live.py`.
    """
    assert "object" in rv.LABEL_SERVED
    assert "subject" in rv.LABEL_SERVED
    assert "event" in rv.LABEL_SERVED
    assert "document" in rv.LABEL_SERVED and "source" in rv.LABEL_SERVED
    # ⛔ NO `assert set(_STATUS_FILTERED_LABELS) >= {"Object", "Subject"}` HERE.
    # It pinned an unchanged constant in a module this diff does not touch, so no
    # mutation of this change could red it — dead weight that reads as coverage
    # (`#13466` cycle 5, P2; rule 3). The property that actually MATTERS — that a
    # graph-terminal-filtered family has a record-side status source, which is the
    # reason serving these two needed the cage rather than two dict entries — is
    # witnessed by a REACHABLE pin over both declarations:
    # `tests/test_13422_object_subject_dense_leg.py::
    # test_every_graph_terminal_filtered_label_has_a_record_status_source`.


def test_the_graph_still_writes_object_and_subject_embeddings():
    """The 2026-11-10 KEEP ruling (#11395): no pass may stop writing them.

    Pinned against the graph fold's SOURCE rather than against a behaviour,
    because the behaviour needs a store and the ruling is about the write
    existing at all. If a future lane reads "retire the expensive parts from
    FalkorDB" as covering these two labels, this reds and names the ruling.
    """
    entities = (Path(__file__).resolve().parent.parent
                / "tortoise" / "projection" / "entities.py").read_text()
    for fn in ("def _upsert_object", "def _upsert_subject"):
        start = entities.index(fn)
        body = entities[start:start + 6000]
        # ⚠️ TWO ACCEPTED SPELLINGS, and the second one is a NARROWING, not a
        # relaxation (#13447). The folds now call `derived_embedding.encode(...)`
        # — the ONE seam, which IS `embeddings.encode_for_row(content, width,
        # bounded=…)` plus the per-write memo that makes the record's identical
        # encode (#13220) free. The ruling is about the WRITE EXISTING, so the
        # assertion below re-proves the delegation rather than trusting a name:
        # a stub called `encode` that stopped encoding would red HERE.
        called = ("derived_embedding.encode(" in body
                  or "encode_for_row(" in body)
        assert called, (
            f"{fn} no longer encodes a vector — the 2026-11-10 KEEP ruling "
            "(#11395 comment 6781921075) forbids removing `:Object`/`:Subject` "
            "embeddings or stopping their write; this needs an explicit reopen, "
            "not a refactor")
    import inspect
    seam = inspect.getsource(derived_embedding.encode)
    assert "embeddings.encode_for_row(" in seam, (
        "`derived_embedding.encode` no longer delegates to "
        "`embeddings.encode_for_row` — the folds' encode would no longer be the "
        "#5008-gated submission step, which is the write the KEEP ruling protects")


def test_a_document_backed_source_DOES_carry_a_vector_while_a_plain_one_does_not():
    """The `:Source` label is written by TWO writers that disagree on embedding.

    `#13265` review cycle-7 F2: the writer's docstrings said "`:Source` carries 0
    embeddings", which is true only of the `SourceCreated` fold. `_upsert_document`
    is a `:Source` writer too (ONTOLOGY §4.4 / D10: a document IS a `:Source`) and
    it computes a vector and writes it with `set_embedding_clause("s")`, so a
    document-backed source carries one. Pinned against the graph fold's SOURCE for
    the same reason the KEEP-ruling test above is: the distinct claim is about
    which writer emits the write, and a behaviour test would need a store.
    """
    entities = (Path(__file__).resolve().parent.parent
                / "tortoise" / "projection" / "entities.py").read_text()
    doc = entities[entities.index("def _upsert_document"):]
    doc_body = doc[:doc.index("\n    def ", 1)] if "\n    def " in doc[1:] else doc
    assert "set_embedding_clause(\"s\")" in doc_body, (
        "_upsert_document no longer writes `s.embedding` — if that write is gone, "
        "a document-backed `:Source` no longer carries a vector and the scoped "
        "docstrings in this file (and the writer's) must be re-measured, not "
        "left claiming the opposite")
    source = entities[entities.index("def _upsert_source"):]
    source_body = source[:source.index("\n    def ", 1)] if "\n    def " in source[1:] else source
    # The WRITE form only, never the bare word: `_upsert_source`'s own comment says
    # "Identity is a canonicalised URL — NEVER an embedding (STORAGE §9.4)", and a
    # substring check on "embedding" read that PROSE as a write (measured while
    # writing this test — the assertion failed on its own comment).
    assert not re.search(r'set_embedding_clause\(|s\.embedding\s*=', source_body), (
        "_upsert_source now writes an embedding — then the GRAPH holds a `:Source` "
        "vector the record's `SourceCreated` rule (`#13418`) was written to "
        "derive the same text for, and that rule's parity claim needs a "
        "re-measure, not a quiet pass")


def test_the_record_binds_a_plain_sources_vector_at_the_plan_level(encoder):
    """`SourceCreated` binds `public.source.embedding` — the `#13418` delivered half.

    The GRAPH counterpart is the test above: `_upsert_source` computes none. The
    record now does, so the served label is answered rather than empty; the
    column/index it lands in already existed
    (`20261109000001_record_embedding_vector.sql`).
    """
    record = {"type": "SourceCreated", "url": "https://example.com/a",
              "title": "a source", "_searchText": "a source"}
    derived = rw.derived_embedding_columns(record)
    assert set(derived.columns) == {"embedding"}, derived
    plan = rp.replay_plan([record], org_id="org", graph_id="g",
                          derived={0: derived.columns})
    upserts = [s for s in plan if s.sql.startswith("INSERT INTO public.source ")]
    assert "embedding" in upserts[0].param_columns


# ════════════════════════════════════════════════════════════════════════════
# 5. #15975 — a PointRevised CONTENT edit derives the point vector
# ════════════════════════════════════════════════════════════════════════════


def test_a_point_content_edit_derives_the_graphs_vector_unbounded(encoder):
    """`update_point(content=…)` re-encodes the graph node from raw `new_content`
    (#4208) and strips that derived vector from the journal, so the record must
    derive it or `public.point.embedding` stays NULL/stale — the GRAPH-ONLY
    `[MITIGATION]` population of #15975. Since #16684, live `_update_point` and
    `PointRevised` mirror each other on `bounded=True` by default while replay
    (or explicit `bounded=False`) runs unbounded."""
    out = rw.derived_embedding_columns(
        {"type": "PointRevised", "id": "p1",
         "new_content": "[MITIGATION] because"})
    assert set(out.columns) == {"embedding"}
    assert out.columns["embedding"] == [0.125] * 384
    assert encoder.text == "[MITIGATION] because"
    assert encoder.bounded == [True], (
        "#16684 aligned PointRevised with sdk._update_point's bounded live "
        f"encode; got bounded={encoder.bounded!r}")
    out_unbounded = rw.derived_embedding_columns(
        {"type": "PointRevised", "id": "p1",
         "new_content": "[MITIGATION] because"},
        bounded=False)
    assert out_unbounded.columns["embedding"] == [0.125] * 384
    assert encoder.bounded == [True, False]


def test_a_point_revision_with_no_content_edit_derives_nothing(encoder):
    """A strength/tags/baseline revision leaves BOTH stores' vectors alone."""
    out = rw.derived_embedding_columns(
        {"type": "PointRevised", "id": "p1", "mitigation_strength": 0.5})
    assert out.columns == {}
    assert encoder.calls == []


def test_a_carried_point_vector_on_a_revision_is_honoured(encoder):
    """A caller vector (or an explicit None clear) is the payload's to bind; the
    graph re-encodes nothing when `embedding` is in the passed props (#5004
    presence-is-ownership), so the record must not derive over it."""
    for carried in ([0.5] * 384, None):
        out = rw.derived_embedding_columns(
            {"type": "PointRevised", "id": "p1", "new_content": "x",
             "embedding": carried})
        assert out.columns == {}
    assert encoder.calls == []


def test_a_point_content_edit_to_empty_CLEARS_the_record_vector(encoder):
    """The graph's revise arm wipes on empty content (`if new_content else None`);
    the record must clear its column too, not keep a vector for old text."""
    out = rw.derived_embedding_columns(
        {"type": "PointRevised", "id": "p1", "new_content": ""})
    assert out.columns == {"embedding": None}
    assert encoder.calls == []


def test_the_point_patch_plan_binds_the_derived_vector():
    """The `NodePatch` arm binds `derived` (a second copy of the split rule had
    left the patch dropping it)."""
    record = {"type": "PointRevised", "id": "p1",
              "new_content": "[MITIGATION] because"}
    derived = {0: {"embedding": [0.75] * 384}}
    plan = rp.replay_plan([record], org_id="org", graph_id="g", derived=derived)
    updates = [s for s in plan if s.sql.startswith("UPDATE public.point ")]
    assert len(updates) == 1
    assert "embedding" in updates[0].param_columns
    bound = updates[0].params[updates[0].param_columns.index("embedding")]
    assert isinstance(bound, str), (
        f"the {type(bound).__name__} vector was bound directly to a jsonb column")
    assert bound.startswith("[0.75, 0.75,"), bound[:40]


def test_a_store_UNWRITABLE_new_content_derives_nothing(encoder):
    """A `new_content` the replay fold refuses (`_annotator_value_ok`) is a
    dropped content edit there — the graph keeps its content AND vector, so the
    record must derive nothing rather than clearing/encoding over it."""
    out = rw.derived_embedding_columns(
        {"type": "PointRevised", "id": "p1", "new_content": "bad\x00text"})
    assert out.columns == {}
    assert encoder.calls == []
