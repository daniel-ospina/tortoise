"""#13447 — ONE derive-and-encode seam; a write pays one model call, a restore lands a vector.

WHAT THIS PINS, and each assertion is a property rather than a restatement of the
code:

1. **One model call per write.** The live write encodes a derived row's text twice
   — once for the record's column (#13220) and once in the graph fold (#7845) — and
   `embeddings.encode_for_row` memoises nothing. Driven through the REAL halves
   (`record_writer.derived_embedding_columns` then `derived_embedding.encode`, the
   call the fold makes) on a counting `compute_embedding`, the pair costs **one**
   model call inside `derived_embedding.write_scope()` and **two** without it. The
   counter-test is deliberate: it is the pre-fix behaviour, so a future "cleanup"
   that drops the scope reds here instead of shipping the second call silently.
2. **The width rule is not bypassed** — the second caller may ask for a different
   store width than the first, and it still gets the answer a fresh encode would
   have produced (nothing re-encoded).
3. **A decline is never memoised** — a bounded `None` belongs to the CALLER's wait
   budget; handing it to a caller that would have waited is the #5004 drop.
4. **The restore lands the vector the row holds** (`record-restore`'s RESTORE half,
   which the #13220 migration header says is open) — through the same
   `node_from_row`/`record_plan` pair the rebuild engine uses, so the assertion is
   on the STATEMENT, not on a helper.
5. **The restore derives where the row holds none** — through the LIVE seam
   (`derived_embedding.derive_row`), unbounded, because a rebuild may not decline
   (§2.0: two restores of one record must agree).
6. **The rulings are not spent**: the `props`-tail refusal still stands, the graph
   copy is still written (nothing here stops it), and no label outside
   `ROW_TEXT_PARTS` gains a vector it never had.
7. **The state this seam CREATES reconciles CLEAN** — after a restore derives a
   vector for a row that holds none, `record-reconcile` still reads the cache
   faithful (the name is CACHE-HELD, not a `field_mismatch`), while a row that
   DOES hold a different vector is still compared and still reads divergent.

DB-FREE: no connection, no graph, no model — `compute_embedding` is a lambda. So
this rides `TORTOISE_TEST_CARVE_OUT=1`.
"""
from __future__ import annotations

import pytest

import tortoise.derived_embedding as de
import tortoise.embeddings as emb
import tortoise.record_writer as rw
from tortoise.cache_projection import (
    NODE_TABLES,
    RECORD_HELD_VECTOR_COLUMNS,
    UNSERVED_VECTOR_LABELS,
    fill_missing_row_vectors,
    node_from_row,
    record_plan,
)

_DIM = 384


@pytest.fixture()
def model_calls(monkeypatch):
    """Count REAL model calls, and make the embedder 'ready' (nothing to wait for).

    ⛔ The counter is on `compute_embedding` — the model seam — not on
    `encode_for_row`. Counting the gated wrapper would measure how many times the
    seam was ENTERED, which is exactly the thing that was already 2; the claim under
    test is about model work (`embeddings._note_embed_encode`'s own unit).
    """
    calls: list[str] = []
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda text, **kw: calls.append(text) or [0.5] * _DIM)
    monkeypatch.setattr(
        emb.EmbeddingModel, "await_write_ready_reason",
        classmethod(lambda cls, budget: None))
    return calls


def _live_pair(record: dict, *, width: int | None = None) -> tuple[object, object]:
    """The two halves of ONE live write, in the order the doors run them.

    The record's derivation (what `write_live_record` does before any fold) and the
    graph fold's encode (what `_upsert_subject`/`_upsert_object` do). `width` is the
    fold's `required_embedding_dim`; the record always asks `None` (its own
    docstring: a store width is not the record's to invent).
    """
    from_record = rw.derived_embedding_columns(record)
    from_fold = de.encode(
        de.compose(record["type"], record).text, width, bounded=True)
    return from_record, from_fold


# ════════════════════════════════════════════════════════════════════════════
# 1. One encode per write — COUNTED
# ════════════════════════════════════════════════════════════════════════════

_RECORD = {"type": "ObjectRegistered", "id": "obj-1", "name": "Acme Corp"}


def test_one_model_call_for_the_pair_inside_the_write_scope(model_calls):
    """The target: a single write pays ONE model call for one text."""
    with de.write_scope("test"):
        from_record, from_fold = _live_pair(_RECORD)
    assert model_calls == ["Acme Corp"], (
        f"a live write paid {len(model_calls)} model call(s) for ONE text: "
        f"{model_calls} — the record's column (#13220) and the graph fold (#7845) "
        f"must share one encode (#13447)")
    assert from_record.columns["embedding"] == [0.5] * _DIM
    assert from_fold == [0.5] * _DIM, (
        "the second caller got a different vector than the first — a memo must "
        "hand back the SAME value, or live and rebuild disagree")


def test_without_a_scope_the_same_pair_pays_twice(model_calls):
    """The counter-test: the pre-#13447 shape, kept so the fix cannot rot silently.

    ⛔ This is not a restatement of the test above — it is the property that makes
    the one above MEANINGFUL. If someone removes `write_scope` from the doors, the
    first test still passes only because the scope is still opened here; if someone
    makes the memo unconditional (a process-wide vector cache, which would be a
    different and riskier change), THIS one fails.
    """
    _live_pair(_RECORD)
    assert len(model_calls) == 2, (
        "outside a write scope the two halves each encode — that is the documented "
        "cost, and the memo is scoped on purpose rather than made global")


def test_the_memo_survives_a_different_store_width(model_calls):
    """The armed-store case: the record asks `None`, the fold asks the store's 384.

    Keying the memo on `(text, width)` would MISS here — i.e. on exactly the
    deployment this issue is about — so the memo is keyed on the TEXT and the width
    is applied to the remembered vector afterwards. That is sound because
    `_degrade_to_width` only DROPS a row, never rescales one: `degrade(raw, W)` is
    the same value a fresh encode at W returns.
    """
    with de.write_scope("test"):
        from_record, from_fold = _live_pair(_RECORD, width=_DIM)
    assert len(model_calls) == 1, model_calls
    assert from_record.columns["embedding"] == [0.5] * _DIM
    assert from_fold == [0.5] * _DIM


#: A document payload, as the record and the fold both receive it.
_DOC = {"type": "DocumentCreated", "id": "doc-1", "title": "My doc",
        "summary": "a summary", "topics": ["topic"]}


def test_a_DOCUMENT_write_pays_ONE_call_too(model_calls):
    """`#13412` landed, so the document pair dedupes — the claim two comments make.

    ⛔ Both `derived_embedding`'s `DocumentCreated` paragraph and
    `projection/entities._upsert_document`'s fold comment assert that a document
    write pays ONE encode, and neither could witness it: the memo is keyed on the
    TEXT, so the pair only dedupes because the record's
    `_document_embedding_parts` CALLS `_build_search_text(title, summary, topics)` —
    the same function the fold passes `st` from. Re-fork that rule back to the
    pre-`#13412` `title + content` and the two legs compose DIFFERENT strings: this
    row reds at 2 calls, and no other row in this file notices (which is why the
    fold comment said "#13412 owns it" while that was true, and why it had to be
    corrected once `#13412` landed — review cycle 8, P3).
    """
    from tortoise.projection.entities import _build_search_text

    with de.write_scope("test"):
        columns = rw.derived_embedding_columns(_DOC)
        fold = de.encode(
            _build_search_text(_DOC["title"], _DOC["summary"], _DOC["topics"]),
            _DIM, bounded=True)
    assert model_calls == ["My doc a summary topic"], (
        f"a DOCUMENT write paid {len(model_calls)} model call(s) {model_calls} — the "
        f"record's document rule and the fold must compose the SAME text (#13412), "
        f"or the text-keyed memo cannot dedupe the pair")
    assert columns.columns["embedding"] == fold == [0.5] * _DIM


def test_a_width_mismatch_still_DROPS_the_vector_for_the_narrower_caller(model_calls):
    """`#4280` is preserved: the memo must not become a width-rule bypass.

    A store declaring 128 cannot hold a 384-wide vector, and `encode_for_row` would
    answer `None` for that caller. The memo hits the same path, so the answer is
    identical — a remembered vector is filtered, never handed over regardless of
    what the caller asked for.
    """
    with de.write_scope("test"):
        from_record = rw.derived_embedding_columns(_RECORD)
        narrow = de.encode(_RECORD["name"], 128, bounded=True)
    assert from_record.columns["embedding"] == [0.5] * _DIM
    assert narrow is None, (
        "a 384-wide vector was written to a store that declares 128 — the memo "
        "bypassed `_degrade_to_width` (#4280)")
    assert len(model_calls) == 1


def test_a_bounded_decline_is_not_memoised(monkeypatch):
    """`#5004`'s direction: a decline is the CALLER's, never inherited.

    The first call declines (its own wait budget ran out); the second would have
    waited. Handing it the `None` would drop a vector this seam has no right to
    drop, so a `None` is never remembered.
    """
    calls: list[str] = []
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda text, **kw: calls.append(text) or [0.5] * _DIM)
    monkeypatch.setattr(
        emb.EmbeddingModel, "await_write_ready_reason",
        classmethod(lambda cls, budget: "budget_expired"))
    with de.write_scope("test"):
        declined = de.encode("Acme Corp", None, bounded=True)
        unbounded = de.encode("Acme Corp", None)
    assert declined is None, "the bounded caller should have declined"
    assert unbounded == [0.5] * _DIM, (
        "an unbounded caller inherited the bounded caller's None — a record-TRUTH "
        "vector would be dropped by a peer's wait budget (#5004)")
    assert len(calls) == 1, calls


def test_the_four_live_doors_carry_the_scope(monkeypatch):
    """The doors that write a derived record AND fold it OPEN the scope, not merely carry a wrapper.

    ⛔ A missing decorator is a COST regression, never a wrong vector — which is why the enumeration
    shape is right for "which doors exist". What it must NOT be is `__wrapped__ is not None`
    (`#13447` review cycle 9, P3): ANY `functools.wraps`-style decorator satisfies that, so the
    PR's headline — a write pays ONE model call — could be reverted on all four doors with every
    suite green. Measured on the old arm: replacing `EventAPI._emit`'s `@one_encode_scope` with a
    no-op decorator that sets `__wrapped__` left `99 passed` across the four seam-related suites,
    while the door bound no memo at all.

    So the claim is now driven BEHAVIOURALLY: the real `write_scope` is wrapped in a recorder and
    each door is CALLED (a dummy receiver, so the body raises immediately — the scope is what this
    row is about), then the recorded scope is asserted to have bound a MEMO. A no-op decorator
    records nothing and reds; the honest decorator records `(qualname, True)`.
    """
    import contextlib

    from tortoise.api import EventAPI
    from tortoise.mining import ConversationMiner
    from tortoise.sdk import TortoiseSDK

    real_scope = de.write_scope
    opened: list[tuple[str, bool]] = []

    @contextlib.contextmanager
    def _recording_scope(name: str = "live-write"):
        with real_scope(name) as memo:
            opened.append((name, de._MEMO.get() is memo))
            yield memo

    monkeypatch.setattr(de, "write_scope", _recording_scope)

    # (door, args that reach the decorator and fail INSIDE the body) — the dummy receiver makes the
    # body raise at its first attribute access, which is exactly what this row wants: the scope has
    # already opened by then, and nothing real is written.
    doors = (
        (EventAPI._emit, (object(), "object.registered")),
        (ConversationMiner._emit_event, (object(), {})),
        (TortoiseSDK._apply_and_journal, (object(), object(), {})),
        (TortoiseSDK._create_entity, (object(), "Object", "x", {}, "object.registered")),
    )
    for door, args in doors:
        opened.clear()
        # The dummy receiver makes the body raise at its first attribute access; the SCOPE is the claim.
        with contextlib.suppress(Exception):
            door(*args)
        expected = getattr(getattr(door, "__wrapped__", None), "__qualname__", None)
        assert opened, (
            f"{door.__qualname__} opened NO `write_scope` when called — it does not carry "
            f"`one_encode_scope`, so that door pays two model calls for one text (#13447). "
            f"`__wrapped__` alone is NOT evidence: any `functools.wraps` decorator satisfies it.")
        assert all(binds for _, binds in opened), (
            f"{door.__qualname__} ran its scope WITHOUT binding a memo: {opened!r} — a scope that "
            f"binds nothing dedupes nothing")
        if expected is not None:
            assert opened[0][0] == expected, (
                f"{door.__qualname__} opened the scope under {opened[0][0]!r}, not its own "
                f"{expected!r} — the door name is what an operator reads in the memo trace")


# ════════════════════════════════════════════════════════════════════════════
# 2. The restore half — a vector the ROW holds reaches the node
# ════════════════════════════════════════════════════════════════════════════

_VECTOR = [0.25] * _DIM


def _row(label: str, **over) -> dict:
    row = {"id": f"{label.lower()}-1", "name": "Acme Corp", "embedding": None,
           "props": {}}
    row.update(over)
    return row


@pytest.mark.parametrize("label", ["Object", "Subject"])
def test_a_row_that_holds_a_vector_restores_it(label, model_calls):
    """The RESTORE half the #13220 migration header says is open.

    ⛔ ASSERTED ON THE STATEMENT, not on `node.props`: `record_plan` →
    `node_statement` is what actually runs against the graph, and `embedding` is
    written in its OWN clause (`vecf32($embedding)`, `stored_form.STORED_VECTOR_PROPS`)
    rather than in `$props` — so a view-only assertion would pass while the writer
    dropped it.
    """
    node = node_from_row(label, _row(label, embedding=_VECTOR))
    assert node.props.get("embedding") == _VECTOR, (
        f"a {label} row holding a vector produced no `embedding` prop — the "
        f"projection dropped a value the record holds (#13447)")
    plan = record_plan([node], [])
    cypher = plan.statements[0].cypher
    assert "vecf32($embedding)" in cypher, cypher
    assert plan.statements[0].params["embedding"] == _VECTOR
    assert model_calls == [], (
        "restoring a vector the record already holds must not call a model — that "
        f"is a PUT-BACK, not a re-derivation; got {model_calls}")


@pytest.mark.parametrize("label", ["Object", "Subject"])
def test_a_row_that_holds_NO_vector_derives_it_through_the_LIVE_seam(
        label, model_calls):
    """A NULL row is derived — by the seam, unbounded, so two restores agree.

    Journal replay re-derives this vector in the fold from the payload text
    (#7845), so a `record-restore` that skipped it would land a graph a
    `rebuild_all` of the same journal would not produce — the §2.0 divergence the
    rebuild engines exist to rule out.
    """
    node = node_from_row(label, _row(label))
    assert node.props.get("embedding") is None
    (filled,) = fill_missing_row_vectors((node,), width=None)
    assert filled.props.get("embedding") == [0.5] * _DIM, (
        f"a {label} row with no stored vector restored VECTORLESS — the restore "
        f"half is still open (#13447)")
    assert model_calls == ["Acme Corp"], model_calls
    # The rebuild asks UNBOUNDED: a decline here would make the restore's output a
    # function of wall-clock timing, so two restores of one record could differ.
    plan = record_plan([filled], [])
    assert "vecf32($embedding)" in plan.statements[0].cypher


def test_object_name_and_title_parity_across_record_graph_and_restore(
        model_calls, monkeypatch):
    """#1843 Slice 1a: one `name + title` text across record, graph and restore.

    The record's column (#13220), the graph fold (`_upsert_object`) and the
    restore (`fill_missing_row_vectors`) must all embed `name + distinct title`
    through the ONE rule (`_object_embedding_parts`) — a second spelling of the
    distinct-title test would let one leg embed the title twice or drop it (the
    §12.2a drift class `#13447` removed).

    The graph leg drives the REAL `_EntityHandlers._upsert_object` fold (with a
    capturing fake graph) rather than re-spelling its encode, so a revert of
    `_upsert_object`'s `compose(...)` call reds here instead of shipping a
    record/graph divergence.
    """
    from tortoise.projection import entities as ent_mod

    record = {"type": "ObjectRegistered", "id": "obj-1",
              "name": "acme/repo1#7", "title": "Fix login"}
    queries: list[tuple[str, dict | None]] = []

    class _FakeResult:
        def __init__(self):
            self.result_set = []

    class _FakeGraph:
        def query(self, cypher, params=None):
            queries.append((cypher, params))
            return _FakeResult()

    class _Fold(ent_mod._EntityHandlers):
        def __init__(self):
            self.g = _FakeGraph()
            self.required_embedding_dim = None

        def _sync_entity_kind_concept_edges(self, *a, **k):
            pass

        def _union_entity_aliases(self, *a, **k):
            pass

        def _persist_extra_props(self, *a, **k):
            pass

    monkeypatch.setattr(ent_mod, "_derived_mirror_required",
                        lambda *a, **k: True)
    with de.write_scope("test"):
        from_record = rw.derived_embedding_columns(record)
        _Fold()._upsert_object({**record, "kindConceptId": "concept:x"})
    fold_params = [p for cypher, p in queries
                   if p and "MERGE (o:Object" in cypher]
    assert fold_params and fold_params[-1]["embedding"] == [0.5] * _DIM, (
        "the real `_upsert_object` fold wrote no name+title vector: "
        f"{fold_params!r}")
    assert from_record.columns["embedding"] == [0.5] * _DIM
    assert model_calls == ["acme/repo1#7 Fix login"], model_calls

    # The restore half derives the SAME text from the record ROW's columns.
    node = node_from_row(
        "Object", {"id": "obj-1", "name": "acme/repo1#7",
                   "title": "Fix login", "embedding": None, "props": {}})
    (filled,) = fill_missing_row_vectors((node,), width=None)
    assert filled.props.get("embedding") == [0.5] * _DIM
    assert model_calls[-1] == "acme/repo1#7 Fix login", model_calls

    # The distinct-title rule collapses a blank or same-title (casefold) Object
    # back to name only, so the name is never double-embedded.
    assert de.compose(
        "ObjectRegistered",
        {"type": "ObjectRegistered", "id": "o", "name": "X",
         "title": "x"}).text == "X"
    assert de.compose(
        "ObjectRegistered",
        {"type": "ObjectRegistered", "id": "o", "name": "X",
         "title": ""}).text == "X"


def test_compose_for_row_object_collapses_same_title_to_name():
    """#1843 Slice 1b: the ROW-side spelling collapses a same-title to name.

    `compose_for_row` is the rebuild caller's rule (`derive_row` →
    `fill_missing_row_vectors`), and it must share `_object_embedding_parts`'
    distinct-title test with `compose` (the live caller) — an Object whose
    ``title`` equals its ``name`` (same case) embeds ONE text, never the name
    twice, and the row/record legs stay in agreement.
    """
    assert de.compose_for_row(
        "Object", {"name": "X", "title": "X"}).text == "X"


def test_the_rebuild_does_not_ask_the_write_bound(monkeypatch, model_calls):
    """`bounded=False` on the rebuild path is load-bearing, and this is the witness."""
    consulted: list[float] = []
    monkeypatch.setattr(
        emb.EmbeddingModel, "await_write_ready_reason",
        classmethod(lambda cls, budget: consulted.append(budget) or "budget_expired"))
    node = node_from_row("Object", _row("Object"))
    (filled,) = fill_missing_row_vectors((node,), width=None)
    assert consulted == [], (
        "the restore consulted the LIVE write bound — a rebuild may not decline "
        "(`encode_for_row`'s own note; §2.0 determinism)")
    assert filled.props.get("embedding") == [0.5] * _DIM


def test_an_ARMED_but_unavailable_embedder_does_not_abort_the_restore(monkeypatch):
    """#13447 review cycle 3, issue 4 — a derivation that RAISES is skipped.

    This is the seam's one encode call site that used to be unguarded. Nothing in
    the chain declines quietly when the embedder is ARMED BUT UNAVAILABLE:
    `EmbeddingModel.get()` raises `EmbedderUnavailableError` when
    `TORTOISE_EMBEDDING_MODEL_REQUIRED` is truthy and the model cannot load, and
    `compute_embeddings` calls it OUTSIDE every `try`. Unguarded, that made
    `rebuild_from_record` — and so `python -m tortoise record-restore` — FAIL in
    exactly the state the flag exists to make loud, where the pre-fix path performed
    no encode at all and completed.

    Non-vacuity: with the `try` removed this test reds by RAISING out of
    `fill_missing_row_vectors`; the sibling arms (`record_writer`'s `skipped`, the four
    folds' `except Exception: pass`) are the shape being mirrored.
    """
    from tortoise.exceptions import EmbedderUnavailableError

    def _unavailable(cls, *args, **kwargs):
        raise EmbedderUnavailableError(
            failure_kind="not_installed", model="bge-small-en-v1.5",
            last_error="Explicitly required but unavailable",
            context="compute_embeddings")

    monkeypatch.setattr(emb.EmbeddingModel, "get", classmethod(_unavailable))
    node = node_from_row("Object", _row("Object"))
    assert node.props.get("embedding") is None
    # The rebuild must COMPLETE (a shipped repair path), leaving the row vectorless
    # rather than aborting the whole restore.
    (filled,) = fill_missing_row_vectors((node,), width=None)
    assert filled.props.get("embedding") is None, (
        "a raising embedder produced a vector — impossible, so this arm is not "
        "measuring what it claims")


def test_a_label_with_no_row_text_rule_is_never_invented(model_calls):
    """The scope stays where the gap was: `source`/`event` are not derived here.

    `public.source.embedding` / `public.event.embedding` are ALREADY projected, so a
    row that holds one restores it with no help from this seam; a row that holds
    none is `#13417`'s recording/backfill question. `#13412` and `#13418` widened the
    RECORD's text table (the document text, and a plain `:Source`'s `_searchText`) and
    neither moved this boundary: a rebuild that suddenly derived for those labels
    would change what the two legs return for `:Source`, which is a separate
    decision with its own evidence rather than a side effect of a restore repair.
    """
    assert "Source" not in de.ROW_TEXT_PARTS
    assert "Event" not in de.ROW_TEXT_PARTS
    source = node_from_row("Source", {"id": "s-1", "url": "u", "name": "Doc",
                                      "props": {}})
    (filled,) = fill_missing_row_vectors((source,), width=None)
    assert filled.props.get("embedding") is None
    assert model_calls == []


# ════════════════════════════════════════════════════════════════════════════
# 3. The rulings this change does NOT spend
# ════════════════════════════════════════════════════════════════════════════


def test_the_props_TAIL_still_refuses_the_name():
    """`#13220`'s kept half: the column is a home, the open tail is still closed.

    The two doors read DIFFERENT sets on purpose — `RECORD_HELD_VECTOR_COLUMNS` for
    the column, the raw schema refusal for the tail. Collapsing them would let a
    payload write the record's authority, which is the exact thing the migration
    says it did not relax.
    """
    from tortoise.cache_projection import CacheProjectionError, _refused

    assert "embedding" in _refused("object")
    assert "embedding" in _refused("subject")
    with pytest.raises(CacheProjectionError):
        node_from_row("Object", {"id": "o", "name": "X",
                                 "props": {"embedding": [0.1]}})


def test_both_labels_are_SERVED_so_the_vector_is_readable():
    """A vector no query leg can reach is a vector `#11747` refuses to store.

    `Object`/`Subject` are in `run_vector_query`'s vocabulary, so putting their
    vector back is legitimate; this pins the dependency rather than assuming it — if
    a label ever leaves the served set, `#11747`'s drop must take precedence over
    this seam's put-back, and that conflict should red here first.
    """
    assert {"Object", "Subject"} <= set(NODE_TABLES)
    assert not ({"Object", "Subject"} & set(UNSERVED_VECTOR_LABELS))
    assert set(RECORD_HELD_VECTOR_COLUMNS) == {"object", "subject"}


def test_the_record_side_table_is_the_seams_ONE_copy():
    """No second text rule: the name the docs cite IS the seam's dict."""
    assert rw._RECORD_EMBEDDING_TEXT is de.TEXT_PARTS_BY_RECORD_TYPE


# ══════════════════════════════════════════════════════════════
# 4. The state the restore CREATES reconciles clean
# ══════════════════════════════════════════════════════════════


def test_the_state_the_restore_CREATES_is_not_reported_divergent():
    """The restore's own output must not read as divergence (#13447 cycle 9, P2).

    `RECORD_HELD_VECTOR_COLUMNS` makes the column door PROJECT `embedding` for
    `object`/`subject`, so the cache legitimately holds a vector for a row whose
    ROW holds none — that row's vector is DERIVED from the text, and `NULL` there
    is a correct state (a row written before the column existed, or one this
    PR's restore derived for). `record_reconcile` builds its placement marks from
    `projected_properties`, which `#13447` widened, so left alone the name became
    a COMPARED field: measured at this head, the faithful pair read
    `divergent` (1 `field_mismatch`) where the pre-change map read `clean` with
    `graph_only=('embedding', 1)` — i.e. `record-reconcile` told operators to
    repair the very state this seam creates, the "permanently divergent" class
    `#9196`'s review graded P1 (`record_reconcile`'s own docstring).

    Non-vacuity, both directions, MEASURED: restore `embedding` to the placement
    map and the `graph_only`/`clean` assertions red at the placement assert above
    (`1 failed`); drop the record side's own properties from
    `_partition_cache_owned`'s keep-set and the CONTROL reds on its `graph_only`
    assertion — the stale vector is then BUCKETED (`(('embedding', 1),)`) instead
    of compared, and a bare `field_mismatches == 1` would NOT catch it, because
    the record-only name reds the count by itself.
    """
    from tortoise import record_reconcile as rr

    class _Result:
        def __init__(self, rows):
            self.result_set = rows

    class _Graph:
        """The minimum `scan_cache_view` needs: one MATCH returning properties."""

        def __init__(self, rows):
            self._rows = rows

        def query(self, cypher, timeout=None):  # signature parity with the driver
            return _Result(self._rows)

    vector = [0.5] * _DIM
    scan = rr.scan_cache_view(
        _Graph([({"id": "o1", "name": "Acme Corp", "embedding": vector},)]),
        labels=["Object"])
    key = "Object:o1"
    assert key in scan.placed, scan.placed
    assert "embedding" not in scan.placed[key], (
        "the reconciler treats a DERIVED vector as a placed-and-compared field — "
        "`projected_properties` widened at #13447 and `record_reconcile` must "
        "subtract RECORD_HELD_VECTOR_COLUMNS back out of the placement half")

    # The row this PR's restore derives for: it holds NO vector, the cache does.
    record_side = {key: {"id": "o1", "name": "Acme Corp"}}
    faithful = rr.reconcile_record_and_cache(
        record_side, scan.view, placed=scan.placed)
    assert faithful.graph_only == (("embedding", 1),), faithful.graph_only
    assert faithful.report.field_mismatches == 0, faithful.report.render()
    assert faithful.verdict() == rr.VERDICT_CLEAN, faithful.report.render()

    # CONTROL — the vector is only partitioned out because the RECORD does not
    # hold one. A record row that DOES hold a different vector is still compared.
    stale = {key: {"id": "o1", "name": "Acme Corp", "embedding": [0.9] * _DIM}}
    divergent = rr.reconcile_record_and_cache(
        stale, scan.view, placed=scan.placed)
    assert divergent.graph_only == (), divergent.graph_only
    assert divergent.report.field_mismatches == 1, divergent.report.render()
    assert divergent.verdict() == rr.VERDICT_DIVERGENT, divergent.report.render()


def test_the_citations_this_move_rotated_name_the_module_that_holds_the_helpers():
    """The `@ed1caed` P3 finding, kept honest: three architecture-doc sentences went
    on naming `record_writer._…_parts` after this PR moved the helpers into
    `derived_embedding`.

    Citing by NAME is the recorded convention (`docs/architecture/S2-DECISION-SEAM.md`
    — "assertions by NAME — never by line number"), and a name is only an assertion
    if it RESOLVES: `record_writer` has no module-level `__getattr__`, so a stale
    spelling sends the reader to a module where the attribute is simply gone.

    Non-vacuous by construction: run against the PRE-FIX docs this reds on the three
    stale spellings it lists, and it also reds if a future move relocates the helpers
    again without re-pointing. The `hasattr` pair is measured in both directions, so a
    move BACK to `record_writer` reds here too rather than rotting the docs silently.
    """
    from pathlib import Path

    from tortoise import derived_embedding, record_writer

    for name in ("_document_embedding_parts", "_source_embedding_parts"):
        assert hasattr(derived_embedding, name), f"derived_embedding must own {name}"
        assert not hasattr(record_writer, name), (
            f"record_writer must NOT own {name} — the seam moved it; if it moves back, "
            "re-point the citations this test checks rather than deleting this guard")

    docs_root = Path(__file__).resolve().parent.parent / "docs"
    names = ("_document_embedding_parts", "_source_embedding_parts")
    stale = []
    for doc in sorted(docs_root.rglob("*.md")):
        text = doc.read_text(encoding="utf-8")
        for name in names:
            if f"record_writer.{name}" in text:
                stale.append(f"{doc.relative_to(docs_root)}: record_writer.{name}")
    assert not stale, (
        "these citations name a module where the helper no longer exists "
        "(`record_writer` defines no module-level `__getattr__`):\n  " + "\n  ".join(stale))

    # The re-point must MOVE each citation, not delete it — a doc that names neither
    # helper through `derived_embedding` lost the pointer instead of fixing it.
    for doc_name in ("architecture/SEARCH-ARCHITECTURE.md", "architecture/STORAGE-ARCHITECTURE.md"):
        text = (docs_root / doc_name).read_text(encoding="utf-8")
        assert any(f"derived_embedding.{name}" in text for name in names), (
            f"{doc_name} names neither helper through `derived_embedding` — the "
            "citation was dropped rather than re-pointed")
