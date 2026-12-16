"""Interface B lived: the record → cache rebuild, on a real engine (#7971).

WHAT THIS PINS — S9's shape, and S3's integration half:

* project a record into FalkorDB, **destroy the cache**, re-project it **from
  the record alone**, and assert the result is the same graph — the `#5285`
  `rebuild == live` assertion with **the record as the source**;
* the projection **writes the known-hot set**, and a bounded projection
  declares itself **partial** — so a read for a record key it did not write is
  `not-hot`, and `apply_residency` turns an `empty` over it into `degraded`,
  never `empty`.

WHY IT IS A SEPARATE FILE FROM `test_cache_projection.py`. The contract tests
are DB-free so they run in every Python lane; this one needs a live FalkorDB and
therefore skips VISIBLY (`tests._live_utils._skip_unless_live_uri`, the #3339
reason) rather than passing vacuously.

TARGETING. The graph must be named `test_*` — `FalkorProjection`'s L2 guard
refuses a bulk wipe on anything else (#2944/C2), which is why this file cannot
reuse the caller's tenant graph.
"""

from __future__ import annotations

import pytest

from tests._live_utils import _skip_unless_live_uri
from tortoise import cache_projection as cp
from tortoise.entity_identity import (
    all_name_holder_ids,
    live_name_holder_ids,
    resolve_entity_id,
)
from tortoise.projection import FalkorProjection
from tortoise.residency import (
    COVERAGE_COMPLETE,
    COVERAGE_PARTIAL,
    RESIDENCY_HOT,
    RESIDENCY_NOT_HOT,
    apply_residency,
    mark_residency,
    read_declaration,
)
from tortoise.status_vocabulary import STATUS_DEGRADED, STATUS_EMPTY

GRAPH_NAME = "test_7971_cache_projection"


def _projection() -> FalkorProjection:
    _skip_unless_live_uri()
    import os

    from tortoise.residency import clear_residency

    proj = FalkorProjection.from_uri(os.environ["TORTOISE_DB_URI"],
                                     graph_name=GRAPH_NAME)
    # Start from a known-empty cache so a run is repeatable on a shared engine.
    proj._wipe_all_nodes(confirm_destructive=True, operation="test-setup")
    clear_residency(proj.g)
    return proj


def _view():
    """A two-Point record with one real edge — the S9 fixture, built from rows.

    `content` and `status` are PRIMARY columns; `openSetProp` rides the `props`
    tail; the edge is a `mitigated_by`-free `aboutObject` from p-1 to the
    `:Object` — whose contract key is its stable `id` since #9881, the `name`
    being a MUTABLE natural key and never the identity (the Interface E rule at
    the edge). The id and the name are deliberately DIFFERENT strings, so the
    edge restored below can only resolve by the id: a `{name: $tgt_key}`
    binding — the pre-#9881 contract — would find nothing and the test reds.
    """
    nodes = [
        cp.node_from_row("Point", {"id": "p-1", "content": "the first claim",
                                   "point_kind": "claim", "status": "live",
                                   "props": {"openSetProp": 7}}),
        cp.node_from_row("Point", {"id": "p-2", "content": "the second claim",
                                   "point_kind": "claim", "status": "live",
                                   "props": {}}),
        cp.node_from_row("Object", {"id": "o-acme", "name": "acme",
                                    "object_kind": "org", "props": {}}),
    ]
    rels = [cp.RecordRelation(
        rel_type="aboutObject", src_label="Point", src_key="p-1",
        tgt_label="Object", tgt_key="o-acme", idx=0, props={})]
    return cp.RecordView(nodes=tuple(nodes), relations=tuple(rels))


def _snapshot(proj: FalkorProjection) -> dict[str, dict]:
    """`{key: props}` for the Points actually in the cache."""
    rows = proj.query(
        "MATCH (n:Point) RETURN n.id, properties(n)").result_set
    return {r[0]: dict(r[1]) for r in rows}


def test_a_record_sourced_rebuild_survives_the_cache_being_destroyed():
    """S9: with the cache DESTROYED, it is fully restorable from the record."""
    proj = _projection()
    view = _view()

    report = proj.rebuild_from_record(view, confirm_destructive=True)
    assert report["source"] == "record"
    assert report["nodes_written"] == len(view.nodes)
    assert report["coverage"] == COVERAGE_COMPLETE
    first = _snapshot(proj)
    assert set(first) == {"p-1", "p-2"}

    # ── destroy the cache, then rebuild from the RECORD ALONE ──────────────
    proj._wipe_all_nodes(confirm_destructive=True, operation="test-destroy")
    assert _snapshot(proj) == {}, "the cache was not actually destroyed"

    proj.rebuild_from_record(view, confirm_destructive=True)
    second = _snapshot(proj)
    assert second == first, "rebuild from the record diverged from the original"

    # The record's own fields are the ones present — and the open-set tail rode
    # through verbatim.
    assert second["p-1"]["content"] == "the first claim"
    assert second["p-1"]["pointKind"] == "claim"
    assert second["p-1"]["openSetProp"] == 7

    # The edge is restored, bound to the :Object by its `id` — never by the
    # `name`, which has not been the key since #9881. This reads back `b.name`,
    # so it can only pass if the id-keyed endpoint resolved to the node NAMED
    # `acme`: the fixture's id is `o-acme`, and nothing binds by a name.
    rels = proj.query(
        "MATCH (a:Point {id:'p-1'})-[:aboutObject]->(b:Object) "
        "RETURN b.name").result_set
    assert [r[0] for r in rels] == ["acme"]


def _props(proj: FalkorProjection, label: str, key_prop: str,
           key: str) -> dict:
    """`properties(n)` for one node, read back from the cache."""
    rows = proj.query(
        f"MATCH (n:{label} {{{key_prop}: $k}}) RETURN properties(n)",
        k=key).result_set
    assert rows, f"no :{label} {{{key_prop}: {key!r}}} in the cache"
    return dict(rows[0][0])


def test_a_record_sourced_node_carries_the_discriminator_the_fold_supplies():
    """LIVE ≠ RECORD closed for the fold's `ON CREATE` discriminator (#9634).

    The residual of #9572 (open, unmerged) — the half that must land WITH it,
    measured on a real engine: `_upsert_subject` writes `s.subjectKind=$sk` with
    the parameter defaulting to `"other"`, and `_upsert_object` writes
    `coalesce($ok, 'other')` / `coalesce($title, '')`. A record row can be
    silent about the kind (no column value), and a cache built from the RECORD
    used to materialize the node WITHOUT `subjectKind`, a property ONTOLOGY §4.2
    (Subject) / §4.3 (Object) lists as required. This test
    builds each node BOTH ways and compares the properties the fold owns.

    ⚠️ The comparison is restricted to the fold's `ON CREATE` properties: a
    record-sourced rebuild does NOT carry the projection-owned `status` cache
    (§2.6) unless the record CARRIES its lifecycle signal — `supersededBy`
    derives `'superseded'`, `cache_projection.DERIVED_FROM_RECORD`, #9974 — and
    the `$now`-defaulted `createdAt` stays divergent too; both are declared in
    their table's docstring, not asserted away here.
    """
    fold_owned = {"subjectKind", "objectKind", "title"}

    # ── the RECORD side: rows that are SILENT about the kind (NULL columns) ──
    rec = _projection()
    view = cp.RecordView(nodes=(
        cp.node_from_row("Subject", {"name": "Probe", "id": "s-rec",
                                     "subject_kind": None, "props": {}}),
        cp.node_from_row("Object", {"name": "AcmeProbe", "id": "o-rec",
                                    "object_kind": None, "title": None,
                                    "props": {}}),
    ))
    rec.rebuild_from_record(view, confirm_destructive=True)
    record_subject = _props(rec, "Subject", "name", "Probe")
    record_object = _props(rec, "Object", "name", "AcmeProbe")

    # ── the FOLD side: the same bare write, through the live/replay clause ──
    rec._wipe_all_nodes(confirm_destructive=True, operation="test-fold-side")
    rec._upsert_subject({"id": "s-fold", "name": "Probe"})
    rec._upsert_object({"id": "o-fold", "name": "AcmeProbe"})
    fold_subject = _props(rec, "Subject", "name", "Probe")
    fold_object = _props(rec, "Object", "name", "AcmeProbe")

    # The defect itself: the property must be PRESENT on both sides.
    assert "subjectKind" in record_subject, (
        "a record-sourced :Subject was materialized without `subjectKind` — "
        "the live ≠ record divergence #9634 measured"
    )
    assert {k: v for k, v in record_subject.items() if k in fold_owned} == \
           {k: v for k, v in fold_subject.items() if k in fold_owned}
    assert {k: v for k, v in record_object.items() if k in fold_owned} == \
           {k: v for k, v in fold_object.items() if k in fold_owned}

    # And the values are the fold's, not something merely non-empty.
    assert record_subject["subjectKind"] == fold_subject["subjectKind"] == "other"
    assert record_object["objectKind"] == fold_object["objectKind"] == "other"
    assert record_object["title"] == fold_object["title"] == ""


def test_a_record_sourced_EVENT_carries_the_one_name_the_record_can_decide():
    """LIVE ≠ RECORD for `:Event`: `eventKind` is CLOSED, and the other six are
    MEASURED as the declared residual (#9721 / #15940).

    `_upsert_event` builds a `props` dict of DEFAULTS and writes all of it with
    `e += $props`, so a FOLD-created `:Event` carries seven properties a record
    row can be silent about. Only `eventKind` is decidable from the row —
    ONTOLOGY §4.5-REQUIRED, supplied by every `:Event` writer, and `''` written
    by the fold alone — so that one is declared and this arm proves it.

    ⛔ THE SECOND HALF IS THE FIX FOR THE OVER-BROAD DECLARATION (#15937 review
    finding 1). The remaining six are NOT declared (five for the writer-class
    reason, `classificationLevel` sequenced behind them), so a record-sourced read
    does
    NOT invent them; this arm measures, on a real engine, that a SESSION-shaped
    row (a second `:Event` writer, which never sets them) comes back with EXACTLY
    the properties that writer's own live node has — no more, no fewer. That is
    the warm/cold agreement the declaration has to preserve, and it is the reason
    the fold-shaped node below still differs (and the label stays unserved).
    """
    fold_owned = {"id", "eventId", "eventKind", "subject", "object",
                  "startedAt", "participants", "classificationLevel", "format"}
    blank = {c: None for c in cp.projected_columns("event")}

    # ── 1. a FOLD-shaped row: `event_kind` NULL, everything else NULL ──
    fold_row = dict(blank, id="e-fold", event_id="e-fold", props={})
    rec = _projection()
    rec.rebuild_from_record(cp.RecordView(
        nodes=(cp.node_from_row("Event", fold_row),)), confirm_destructive=True)
    cold_fold = _props(rec, "Event", "id", "e-fold")

    rec._wipe_all_nodes(confirm_destructive=True, operation="test-fold-side")
    rec._upsert_event({"type": "EventRecorded",
                       "event": {"eventId": "e-fold", "name": "probe"}})
    live_fold = _props(rec, "Event", "id", "e-fold")

    # THE CLOSED HALF: the §4.5-REQUIRED discriminator, identical on both doors.
    assert "eventKind" in cold_fold, (
        "a record-sourced :Event was materialized without `eventKind` — the "
        "live ≠ record divergence #9721 measured, and the ONTOLOGY §4.5-"
        "REQUIRED discriminator")
    assert cold_fold["eventKind"] == live_fold["eventKind"] == ""

    # THE DECLARED RESIDUAL, MEASURED: the fold's other six create values are
    # still missing from the record side. ⛔ This is the divergence `#15940`
    # owns, and it is why `ENTITY_UNION_LABELS` does not serve `Event`. If a
    # future change closes it, this assertion reds and the union question is
    # re-opened with evidence — that is the point of measuring it.
    residual = {"subject", "object", "startedAt", "participants",
                "classificationLevel", "format"}
    assert {k for k in residual if k in live_fold} == residual, (
        "the fold stopped writing one of its `props` defaults — re-derive "
        "#15940 before trusting this measurement")
    assert not (residual & set(cold_fold)), (
        "a record-sourced :Event gained one of the six UNDECLARED names — "
        "another `:Event` writer leaves them bare, so the record cannot decide "
        "them (#15940); the over-broad declaration is back")

    # `endedAt`/`parentEvent` are absent on BOTH sides: no default in the fold,
    # and `SET e += $props` removes a null-valued key.
    assert "endedAt" not in cold_fold and "endedAt" not in live_fold
    assert "parentEvent" not in cold_fold and "parentEvent" not in live_fold
    # The identity the issue listed as LOST is present and equal on both sides —
    # #15734 made `id` the Event's contract key, so the row always carries it.
    assert cold_fold["id"] == live_fold["id"] == "e-fold"
    assert cold_fold["eventId"] == live_fold["eventId"] == "e-fold"

    # ⛔ THE PRESENT-NULL PRODUCER (#15937 review cycle 2, finding 1). A payload
    # that sends `eventKind: null` and one that omits the key both land in the
    # record as `event_kind IS NULL`, so the fold must write the SAME thing for
    # both — otherwise the cold fill is right for one and fabricates for the
    # other. Measured here on a real engine: `SET e += $props` removes a null map
    # value, so before `or ""` this node carried NO `eventKind` at all and this
    # assertion is what reds.
    # ⛔ AND EVERY DEFAULT IN THE MAP, not just `eventKind` (#9721 review cycle
    # 5, P3-1): the fold's other five defaulted names had the SAME absent-vs-
    # present-null split, so a `null` producer built a different node from an
    # omitting one while the record saw one shape. All of them are `or` now.
    rec._wipe_all_nodes(confirm_destructive=True, operation="test-null-kind")
    rec._upsert_event({"type": "EventRecorded",
                       "event": {"eventId": "e-null", "name": "probe",
                                 "eventKind": None, "subject": None,
                                 "object": None, "startedAt": None,
                                 "participants": None,
                                 "classificationLevel": None,
                                 "format": None}})
    live_null = _props(rec, "Event", "id", "e-null")
    assert (live_null.get("participants"), live_null.get("classificationLevel"),
            live_null.get("format")) == ([], "internal", "jsonl"), (
        "a `null`-carrying producer left the fold's defaults UNWRITTEN "
        f"(got {live_null.get('participants')!r}, "
        f"{live_null.get('classificationLevel')!r}, {live_null.get('format')!r}) "
        "— `dict.get(k, default)` fires on an absent key only, so `None` rode "
        "into `SET e += $props` and Cypher REMOVED the property (#9721)")
    assert (live_null.get("subject"), live_null.get("object"),
            live_null.get("startedAt")) == ("", "", "")
    assert live_null.get("eventKind") == "", (
        "a producer that sent `eventKind: null` left the live node WITHOUT the "
        "ONTOLOGY §4.5-REQUIRED discriminator while the record stores the "
        "absence — then a NULL column does not decide the name, and the cold "
        f"fill fabricates on this node (got {live_null.get('eventKind')!r})")
    # …and the cold twin of that row agrees with it.
    cold_null = cp.node_from_row(
        "Event", dict(blank, id="e-null", event_id="e-null", props={})).props
    assert cold_null["eventKind"] == live_null["eventKind"] == ""

    # ── 2. a SESSION-shaped event: warm == cold, with NOTHING invented ──
    # The live node is written the way `sdk._session_event_write` writes it: the
    # same MERGE clause and the same prop names, and it never sets
    # `subject`/`object`/`participants`. The record row is what that write
    # journals (the dict verbatim), so the two must agree property for property.
    session_live = {
        "id": "e-session", "eventId": "e-session", "name": "a session",
        "eventKind": "AgentSession", "startedAt": "2026-01-01T00:00:00Z",
        "classificationLevel": "internal", "format": "markdown",
    }
    rec._wipe_all_nodes(confirm_destructive=True, operation="test-session-side")
    #
    # ⛔ The WARM side is a SEVEN-NAME SUBSET of `_session_event_write`'s own
    # `props` dict, and the docstring says "subset" on purpose (#15937 review
    # cycle 10, P3-2 — an earlier revision called it "the same prop names", which
    # it is not): the writer's real dict carries 17, and the other ten are either
    # props-TAIL names this row does not set (`agent`, `file_hash`, `topics`,
    # `message_count`, `content_metadata`), columns this arm leaves NULL
    # (`session_id`, `keywords`, `captured_at`, `event_status`), or `session_id`
    # specifically, whose graph property is the snake spelling the writer mints
    # while the record canonicalises it to `sessionId` — the declared
    # snake/camel non-injectivity `#7955`/`#7968` own, which no parity arm can
    # close.
    #
    # ⇒ WHAT THIS ARM PROVES, stated as narrowly as it holds: for the names the
    # row CARRIES, the record-sourced map equals the writer's values, and NO name
    # is ADDED for the columns it is silent about. It does NOT prove "the live
    # session node and the cold node carry the same 17 keys" — that would need the
    # tail names in the row and a ruling on the snake/camel pair.
    # `tests/test_cache_projection.py` pins that the writer still supplies
    # `eventKind`.
    session_row = dict(blank, id="e-session", event_id="e-session",
                       name="a session", event_kind="AgentSession",
                       started_at="2026-01-01T00:00:00Z",
                       classification_level="internal", format="markdown",
                       props={})
    cold_session = cp.node_from_row("Event", session_row).props

    # And the GRAPH a record-sourced rebuild materialises carries that same map —
    # measured, not just computed, so "nothing is invented" is a claim about the
    # cache and not only about the row mapper.
    rec._wipe_all_nodes(confirm_destructive=True, operation="test-session-side")
    rec.rebuild_from_record(cp.RecordView(
        nodes=(cp.node_from_row("Event", session_row),)),
        confirm_destructive=True)
    rebuilt_session = _props(rec, "Event", "id", "e-session")
    assert set(rebuilt_session) >= set(session_live), (
        "the rebuilt :Event is MISSING a property the live session writer "
        f"writes: {sorted(set(session_live) - set(rebuilt_session))}")
    assert set(rebuilt_session) - set(session_live) <= {"_nid", "_graph_id"}, (
        "the rebuilt :Event carries properties the live session writer never "
        f"writes: {sorted(set(rebuilt_session) - set(session_live))}")

    assert {k: v for k, v in cold_session.items() if k in fold_owned} == \
           {k: v for k, v in session_live.items() if k in fold_owned}, (
        "a record-sourced :Event disagreed with the LIVE session writer's own "
        "values for a name the row CARRIES — the warm/cold divergence "
        "`record_serve` forbids (#15940)")
    # ⛔ The property SETS must match too, not just the fold-owned values: an
    # invented key is exactly the harm, and a value comparison restricted to the
    # fold's names cannot see one (`subject: ""` would compare absent-vs-present
    # only if it were in the intersection). Nothing is added for the names this
    # writer leaves bare — `subject`/`object`/`participants` are absent on BOTH.
    # ⛔ NARROWLY: no name is ADDED. `set(cold) == set(modeled warm)` is true here
    # because both sides are the same seven names — so read it as "the fill did
    # not invent a sibling for any silent column", never as "the two stores carry
    # the same 17 keys".
    assert set(cold_session) == set(session_live), (
        "the record-sourced :Event gained or lost a name against the writer's "
        f"seven modelled ones — cold-only {sorted(set(cold_session) - set(session_live))}, "
        f"model-only {sorted(set(session_live) - set(cold_session))}")
    assert not ({"subject", "object", "participants"} & set(cold_session)), (
        f"a record-sourced :Event invented a name the session writer leaves "
        f"bare: {sorted({'subject', 'object', 'participants'} & set(cold_session))}"
        " — that is the #15940 fabrication")


def test_no_field_is_written_that_the_record_does_not_claim():
    """S3's contract clause, against the live graph rather than the plan."""
    proj = _projection()
    view = _view()
    proj.rebuild_from_record(view, confirm_destructive=True)
    written = _snapshot(proj)["p-1"]
    record_props = dict(next(n for n in view.nodes if n.key == "p-1").props)
    # The graph adds its own bookkeeping on write (`embedding_verbatim` is only
    # written when a vector or the marker is present — here neither is), so the
    # assertion is one-directional: every key in the cache except the engine's
    # own vector bookkeeping must have a PRIMARY claim in the record.
    extras = set(written) - set(record_props) - {"_nid", "_graph_id"}
    assert extras == set(), f"cache-only field(s) with no record claim: {extras}"


def test_a_bounded_projection_declares_partial_and_reads_not_hot():
    """The cold region: an unwritten record key is `not-hot`, never `empty`.

    The declaration is written by the projection and read back through
    `#7952`'s reader, so this pins the two halves TOGETHER: the writer derives
    coverage from what it materialised, and the marker turns a miss over a key
    the declaration does not cover into a directive — and `apply_residency`
    refuses to let that read stand as `empty`.
    """
    proj = _projection()
    view = _view()
    report = proj.rebuild_from_record(view, confirm_destructive=True, limit=1)
    assert report["nodes_written"] == 1
    assert report["coverage"] == COVERAGE_PARTIAL

    declaration = read_declaration(proj.g)
    assert declaration.coverage == COVERAGE_PARTIAL
    # A key the cache does NOT hold — read from the cache, so the test cannot
    # assume which end of the deterministic order `limit=1` kept.
    present = set(_snapshot(proj))
    omitted = next(k for k in ("p-1", "p-2") if k not in present)
    assert declaration.hot_keys, "a partial declaration must enumerate what it wrote"

    marker = mark_residency(declaration, hits=0, key=cp.declared_key("Point", omitted))
    assert marker == RESIDENCY_NOT_HOT
    assert apply_residency(STATUS_EMPTY, marker) == STATUS_DEGRADED

    # ...and the record itself still answers: the key is omitted from the CACHE,
    # not lost from the record. That distinction is the whole point.
    assert omitted in {n.key for n in view.nodes}


def test_a_homonymous_pair_bounded_between_labels_declares_partial():
    """⛔ THE IDENTITY IS `(label, key)`, proven through the real API.

    `Object` and `Subject` are two record nodes with ONE key string — both keyed
    `id` since #9881 (`KEY_PROPERTY` no longer gives either one `name`), and both
    given the id `acme` here. A bound that cuts between them —
    the documented `limit` mode, nodes sorted by `(label, key)` — writes one and
    omits the other. A key-only declaration calls that `complete`, and a miss on
    the OMITTED label then stands as `empty`: the §17.2 *"no such node"* false
    negative the marker exists to prevent.
    """
    proj = _projection()
    view = cp.RecordView(nodes=(
        cp.node_from_row("Object", {"id": "acme", "name": "acme",
                                    "object_kind": "org", "props": {}}),
        cp.node_from_row("Subject", {"id": "acme", "name": "acme",
                                     "subject_kind": "org", "props": {}}),
    ))
    report = proj.rebuild_from_record(view, confirm_destructive=True, limit=1)
    assert report["nodes_written"] == 1
    assert report["coverage"] == COVERAGE_PARTIAL, (
        "a bound that omitted one label's node declared complete coverage"
    )

    declaration = read_declaration(proj.g)
    assert declaration.coverage == COVERAGE_PARTIAL
    # `(label, key)` sort order keeps Object/acme and omits Subject/acme.
    assert declaration.covers(cp.declared_key("Object", "acme"))
    assert not declaration.covers(cp.declared_key("Subject", "acme"))

    marker = mark_residency(
        declaration, hits=0, key=cp.declared_key("Subject", "acme"))
    assert marker == RESIDENCY_NOT_HOT
    assert apply_residency(STATUS_EMPTY, marker) == STATUS_DEGRADED, (
        "the omitted label's miss was allowed to stand as `empty`"
    )
    # The written label is still hot — the marker did not simply fire always.
    assert mark_residency(
        declaration, hits=0, key=cp.declared_key("Object", "acme")) == RESIDENCY_HOT


def _view_with_an_unserved_vector():
    """One `:Session` record row carrying a vector through the open-set `props` tail.

    `public.session` has no `embedding` column and its `props` CHECK constrains nothing, so this
    is the #11747 shape: a vector the cache must DROP (no query leg serves `Session`) — and the
    one a rebuild has to REPORT, because the drop deletes something a previous cache held.
    """
    node = cp.node_from_row("Session", {"id": "s-1", "turn_count": 2,
                                        "props": {"embedding": [0.5, 0.25]}})
    assert node.dropped_vectors, node.props  # non-vacuity: the drop is in the view
    return cp.RecordView(nodes=(node,), relations=())


def test_a_REFUSED_rebuild_does_not_LOG_a_drop_it_never_made(caplog):
    """`#11747` round-3 review, finding 2 — the log describes a run that RAN.

    The drop warning used to sit ABOVE `_assert_destructive_confirmed` / `_assert_test_graph`, so
    a REFUSED rebuild left a past-tense log line claiming vectors were dropped over a cache that
    was never touched — a rebuild that lost nothing reading as one that deleted, the exact
    false-signal class the report was added to remove.

    ⚠️ Both directions, so neither half is vacuous: a refused run must log NOTHING, and the same
    view authorised must log the drop and report the count.
    """
    import logging

    proj = _projection()
    view = _view_with_an_unserved_vector()

    with caplog.at_level(logging.WARNING), pytest.raises(
            RuntimeError, match="Graph guard: rebuild_from_record performs"):
        proj.rebuild_from_record(view, confirm_destructive=False)
    claimed = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert not claimed, (
        "a REFUSED rebuild logged a drop it never made — the cache was not touched: "
        f"{claimed}")

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        report = proj.rebuild_from_record(view, confirm_destructive=True)
    assert report["dropped_vectors"] == 1, report
    logged = [r.getMessage() for r in caplog.records if "#11747" in r.getMessage()]
    assert logged, "an authorised rebuild dropped a vector and said nothing in the log"
    # ⛔ `#12015` review: the WORDING is part of what the operator reads, and it was
    # pinned nowhere — reverting it to the pre-`#12015` "on unserved label(s)" red no
    # test in the tree. The count is beside a TARGET now (a record label OR an edge
    # type), so the line must not call them all labels.
    message = "\n".join(logged)
    assert "target(s) with no query path" in message, message
    assert "#12015" in message, (
        "the warning does not name both rules it implements (a node rule and an edge "
        f"rule): {message}")


def test_an_EDGE_vector_is_dropped_AND_named_as_a_relationship_in_the_log(caplog):
    """`#12015` — the EDGE half of the same warning, through a real rebuild.

    A relation row's open-set `props` bag can carry a vector, and a relationship has no
    label at all, so the projection drops it and reports `<relationship:TYPE>`. Both the
    REPORT key and the LOG line must say so: an operator reading "the nodes are restored"
    over a drop whose survivor was an edge has been told the wrong object.
    """
    import logging

    proj = _projection()
    rel = cp.relation_from_row({
        "rel_type": "aboutObject", "src_label": "Point", "src_key": "p-1",
        "tgt_label": "Object", "tgt_key": "o-acme", "idx": 0,
        "props": {"embedding": [0.5, 0.25]}})
    assert rel.dropped_vectors, rel.props  # non-vacuity: the drop is in the view
    node = cp.node_from_row("Point", {"id": "p-1", "content": "the first claim",
                                      "point_kind": "claim", "status": "live",
                                      "props": {}})
    obj = cp.node_from_row("Object", {"id": "o-acme", "name": "acme",
                                      "object_kind": "org", "props": {}})
    view = cp.RecordView(nodes=(node, obj), relations=(rel,))

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        report = proj.rebuild_from_record(view, confirm_destructive=True)
    assert report["dropped_vectors"] == 1, report
    assert report["dropped_vector_labels"] == ["<relationship:aboutObject>"], report
    message = "\n".join(r.getMessage() for r in caplog.records
                         if "#12015" in r.getMessage())
    assert message, (
        "an authorised rebuild dropped an EDGE vector and said nothing in the log: "
        f"{[r.getMessage() for r in caplog.records]}")
    assert "<relationship:aboutObject>" in message, message
    assert "target(s) with no query path" in message, message
    # And the EDGE itself survived: the relationship is kept, only its vector is gone.
    assert proj.query(
        "MATCH (:Point {id:'p-1'})-[r:aboutObject]->(:Object {id:'o-acme'}) "
        "RETURN r.embedding").result_set[0][0] is None


def test_a_PRODUCTION_graph_refusal_does_not_log_a_drop_it_never_made(caplog):
    """`#11747` round-3 review, finding 2 — the L2 arm, which is the one production hits.

    The pin above exercises the L1 (destructive-token) refusal only, so a warning placed BETWEEN
    the two guards kept it green while restoring the defect for the case the finding is actually
    about: `_assert_test_graph` refuses every `org_<org>` name (`record_restore.py:55` states it:
    that guard "fires on every production graph name"), so a rebuild over a tenant would log
    `dropped N vector(s)` over a cache that was never touched.

    ⛔ The name is PRODUCTION-SHAPED on purpose: that is the input the L2 guard exists for. The
    refusal happens before any wipe — `_assert_test_graph` sits ABOVE `_wipe_all_nodes` **and**
    above the post-guard `_ensure_indexes()` — so the guard this test is named for is reached
    either way.

    ⛔ …and the fixture must not create the graph it refuses to write to, or the docstring below
    is the #11389 "a claim that does not match the code" defect in the file that tests for it.
    `from_uri`'s DEFAULTS MINT IT: `ensure_indexes=True` runs `_ensure_indexes()`'s DDL and the
    open-time health probe is itself a `GRAPH.QUERY` that creates a graph the store does not
    hold. Measured on a private lane at `origin/main@0dca7fcad`, `GRAPH.LIST` filtered to the
    probe names — default flags → the graph APPEARS; the write-freedom PAIR → it does not:

        BEFORE any arm:                    []
        AFTER default-flags construction:  ['org_12043_default']
        AFTER pair construction:           (unchanged — nothing minted)

    So the construction uses the PAIR `skip_health_check=True, ensure_indexes=False` — the
    module's own rule (*"Write-freedom is the PAIR"*, `tortoise/projection/__init__.py:11841`),
    pinned by *"⛔ `ensure_indexes=False` ALONE still WRITES — the pair is the guarantee"* in
    `test_write_freedom_needs_the_flag_PAIR_not_ensure_indexes_alone`
    (`tests/test_10017_turn_parity_census.py:1362`). It is safe on THIS path precisely because
    the L2 refusal precedes the post-guard `_ensure_indexes()`: the arm still raises for the
    guard it exists to pin.
    """
    import logging
    import os

    _skip_unless_live_uri()
    prod = FalkorProjection.from_uri(os.environ["TORTOISE_DB_URI"],
                                     graph_name="org_11747_l2_pin",
                                     skip_health_check=True, ensure_indexes=False)
    view = _view_with_an_unserved_vector()

    with caplog.at_level(logging.WARNING), pytest.raises(
            RuntimeError, match="REFUSING to run bulk DETACH DELETE on non-test graph"):
        prod.rebuild_from_record(view, confirm_destructive=True)
    claimed = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert not claimed, (
        "an L2-refused rebuild over a production-shaped graph logged a drop it never made: "
        f"{claimed}")


def test_rebuild_from_record_refuses_without_the_destructive_token():
    """L1 (#2944) is not bypassed by the new source.

    ⛔ ``_view()`` is built OUTSIDE the raise block, and the raised TYPE is
    pinned by message, on purpose: ``_view()`` can itself raise
    ``UnprojectableRecord``, which IS a ``RuntimeError``
    (``CacheProjectionError(RuntimeError)``, ``tortoise/cache_projection.py:349``),
    so a row the contract refuses satisfied this assertion on its own — measured
    on ``origin/main@4c797596d``, this test passed VACUOUSLY while ``_view()``
    was raising ``no contract key at object.id``, and only the other four reds
    made the breakage visible. Building the fixture first and matching the gate's
    own message is what makes this test about L1 rather than about the fixture.
    """
    proj = _projection()
    view = _view()
    with pytest.raises(RuntimeError, match="Graph guard: rebuild_from_record performs"):
        proj.rebuild_from_record(view, confirm_destructive=False)


def test_a_record_sourced_rebuild_keeps_a_superseded_entity_terminal():
    """#9974 — the rebuilt cache must not resurrect a TERMINAL entity as LIVE.

    The measured defect, end to end on a real engine. `Object.status` /
    `Subject.status` are §2.6's **projection-owned cache**: the record correctly
    refuses to store the name, and NOTHING computed it, so a record-sourced
    rebuild materialized every superseded entity with no `status`. `live.
    _terminal_excluded` reads an ABSENT status as LIVE *by design* (its own rule
    for legacy nodes), so after the rebuild:

    * `MATCH (o:Object) RETURN o.status` was `null`, not `'superseded'`;
    * `live_name_holder_ids` counted the superseded Object as a live holder, and
      `resolve_entity_id` RESOLVED its name — the exact D2 shape
      `tortoise/entity_identity.py` exists to refuse (*"a TERMINAL-only holder
      … is never resolved to a terminal id"*), and the twin of #9962 on the
      record→cache route.

    The carrier is the record's own PRIMARY columns: both supersession folds
    write `status` alongside them, so the cache derives the lifecycle value from
    the columns it does hold (`cache_projection.DERIVED_FROM_RECORD`). The
    assertion is on the READ consequence, not just the property: a value written
    but not honoured by the identity read would leave the defect in place.

    ⚠️ TWO carriers, because the record emits each ALONE. `o-idonly` below is
    the id-only (legacy §6b) shape: `ObjectSuperseded` with no `supersedes_by`,
    which the record writes as `superseded_at` only — and which the fold replays
    as `status='superseded'` with `supersededBy=''`. A `supersededBy`-only
    derivation derives nothing for it, so it comes back LIVE: #9974 itself, on
    the shape `test_status_projection.py::…_legacy_6b_id_only_shape_supersedes`
    pins as still reachable.
    """
    proj = _projection()
    view = cp.RecordView(nodes=(
        cp.node_from_row("Object", {"id": "o-alpha", "name": "alpha",
                                    "object_kind": "core:org",
                                    "superseded_by": "alpha-v2", "props": {}}),
        cp.node_from_row("Object", {"id": "o-alpha-v2", "name": "alpha-v2",
                                    "object_kind": "core:org", "props": {}}),
        cp.node_from_row("Subject", {"id": "s-role", "name": "role",
                                     "subject_kind": "team",
                                     "superseded_by": "role-v2", "props": {}}),
        cp.node_from_row("Subject", {"id": "s-role-v2", "name": "role-v2",
                                     "subject_kind": "team", "props": {}}),
        # id-only legacy supersession: `superseded_at` ONLY, `supersededBy` ''
        cp.node_from_row("Object", {"id": "o-idonly", "name": "beta",
                                    "object_kind": "core:org",
                                    "superseded_at": "2026-01-01T00:00:00Z",
                                    "props": {}}),
    ))
    proj.rebuild_from_record(view, confirm_destructive=True)

    # ── the property the live fold would have written ──────────────────────
    assert _props(proj, "Object", "id", "o-alpha").get("status") == "superseded", (
        "the rebuilt :Object lost its lifecycle status — a superseded entity "
        "comes back LIVE to every _terminal_excluded reader (#9974)"
    )
    assert _props(proj, "Subject", "id", "s-role").get("status") == "superseded", (
        "the rebuilt :Subject lost its lifecycle status (#1423's half of the "
        "same §2.6 cache)"
    )
    assert _props(proj, "Object", "id", "o-idonly").get("status") == "superseded", (
        "an id-only supersession (superseded_at, blank superseded_by) came "
        "back with no status — the record's OTHER PRIMARY carrier was not read"
    )
    # …and the LIVE successor is untouched by the derivation.
    assert "status" not in _props(proj, "Object", "id", "o-alpha-v2"), (
        "the derivation invented a status on a row the record is silent about"
    )

    # ── the READ consequence the defect is about ───────────────────────────
    assert live_name_holder_ids(proj.g, "Object", "alpha") == [], (
        "the superseded Object is counted as a LIVE name holder after the "
        "rebuild — the rebuild route resurrected it"
    )
    assert all_name_holder_ids(proj.g, "Object", "alpha") == ["o-alpha"], (
        "the terminal holder must still exist as a holder, or 'refused' is "
        "indistinguishable from 'absent name' (#3633 §B.1)"
    )
    assert resolve_entity_id(proj.g, "Object", "alpha") is None, (
        "resolve_entity_id resolved a name to a SUPERSEDED id — the D2 "
        "refusal entity_identity.py exists to make"
    )
    # The id-only shape's read consequence, which is the whole point of
    # covering the second carrier: without it the name resolves to the
    # superseded id again.
    assert live_name_holder_ids(proj.g, "Object", "beta") == [], (
        "the id-only superseded Object is a LIVE name holder after the rebuild "
        "— #9974 unfixed on the shape the record writes with superseded_at"
    )
    assert all_name_holder_ids(proj.g, "Object", "beta") == ["o-idonly"]
    assert resolve_entity_id(proj.g, "Object", "beta") is None, (
        "resolve_entity_id resolved an id-only superseded name — the D2 "
        "refusal is bypassed on the second carrier"
    )


def test_a_connector_tracked_object_rebuilds_to_the_STAGE_the_live_fold_wrote():
    """#10198's verification, measured on ONE engine against the LIVE writer —
    and ⛔ the axis it verifies is the POSITION one since #11824 S0.

    The live writer is the real `_fold_object_status` (not a fixture constant),
    so this compares the record-side fold with the fold it claims to reproduce:

        live:   github.issue.open -> github.issue.closed -> pipelineStageId='done'
        rebuild from the record's event stream -> the SAME stage

    MEASURED at `aa91caaee2`, with this pin still reading `status == 'completed'`:

        the live fold did not write `completed` — the comparison below would be
        vacuous

    That is not a flake: the fold writes NO `status` at all. A work item's
    position is a STAGE (`advance_stage`, the `terminal` slot), and S0 moved the
    connector fold onto that axis, so `status` is now NULL by design — which is
    exactly why the pin was silent rather than wrong: it asserted a word the
    writer no longer writes, and every assertion after it compared `None` to
    `None`. `status is None` is therefore asserted EXPLICITLY below: if a later
    change starts writing the lifecycle axis here again, this pin says so.

    The original claim — *the rebuilt node must reproduce the live node, and with
    no event stream the cache must fabricate nothing* — is unchanged, and the
    measured live values are `pipelineStageId='done'`, `pipelineStageKey=
    'core:workitem'`, `isClosed=True`.
    """
    proj = _projection()
    proj.g.query(
        "MERGE (o:Object {id:$id}) SET o.name=$n, o.objectKind='issue'",
        params={"id": "o-issue", "n": "issue-1"})
    proj._fold_object_status("issue-1", "github.issue.open")
    proj._fold_object_status("issue-1", "github.issue.closed")
    live = _props(proj, "Object", "id", "o-issue")
    assert live.get("pipelineStageId") == "done", (
        "the live fold did not write the terminal stage — the comparison below "
        f"would be vacuous: {live!r}")
    assert live.get("isClosed") is True, (
        f"the terminal stage must close the row: {live!r}")
    assert live.get("status") is None, (
        "the connector fold writes the POSITION axis, not the lifecycle one "
        f"(#11824 S0) — a `status` here means the axes have been re-merged: {live!r}")

    view = cp.RecordView(
        nodes=(cp.node_from_row("Object", {
            "id": "o-issue", "name": "issue-1", "object_kind": "issue",
            "props": {}}),),
        lifecycle_events=(
            cp.LifecycleEvent(seq=1, event_kind="github.issue.open",
                              object_name="issue-1"),
            cp.LifecycleEvent(seq=2, event_kind="github.issue.closed",
                              object_name="issue-1"),
        ),
    )
    # ── destroy the cache, then rebuild from the RECORD alone ──────────────
    proj._wipe_all_nodes(confirm_destructive=True, operation="test-destroy")
    proj.rebuild_from_record(view, confirm_destructive=True)
    rebuilt = _props(proj, "Object", "id", "o-issue")
    assert rebuilt.get("pipelineStageId") == live["pipelineStageId"] == "done", (
        "the rebuilt :Object does not carry the connector STAGE the live graph "
        f"held (#10198 / #11824 S0): live={live!r} rebuilt={rebuilt!r}")
    assert rebuilt.get("isClosed") is True, (
        f"the rebuilt row lost the closed marker: {rebuilt!r}")
    assert rebuilt.get("status") is None, (
        f"the rebuild fabricated a lifecycle word: {rebuilt!r}")

    # ── the same events WITHOUT the stream: the defect this closes ─────────
    proj._wipe_all_nodes(confirm_destructive=True, operation="test-destroy")
    proj.rebuild_from_record(
        cp.RecordView(nodes=view.nodes), confirm_destructive=True)
    _bare = _props(proj, "Object", "id", "o-issue")
    assert "status" not in _bare, (
        "this is the pre-#10198 shape and it must stay measurable: with no event "
        "stream the record has no lifecycle signal and the cache must not "
        "fabricate one — the row-level derivation only covers supersession")
    # ⛔ …and the same for the POSITION axis (#11824 S0), which is the axis the
    # connector fold writes: a stage with no event stream would be fabricated
    # state, and it would read as CURRENT to every stage reader.
    assert "pipelineStageId" not in _bare and "isClosed" not in _bare, (
        "with no event stream the cache must not fabricate a stage either: "
        + repr(_bare))


def test_a_superseded_work_item_is_not_resurrected_by_a_connector_event():
    """The terminal guard, end to end on the rebuild path.

    A dual-tracked work item superseded conversationally and later closed on
    GitHub comes back `completed` without the guard — visible in
    `recall_state`'s default view, which is the #2164/#3309 defect re-opened on
    the record path.
    """
    proj = _projection()
    view = cp.RecordView(
        nodes=(cp.node_from_row("Object", {
            "id": "o-dup", "name": "issue-9", "object_kind": "issue",
            "superseded_by": "o-dup-v2", "props": {}}),),
        lifecycle_events=(
            cp.LifecycleEvent(seq=1, event_kind="github.issue.closed",
                              object_name="issue-9"),
        ),
    )
    proj.rebuild_from_record(view, confirm_destructive=True)
    assert _props(proj, "Object", "id", "o-dup").get("status") == "superseded"
    assert resolve_entity_id(proj.g, "Object", "issue-9") is None, (
        "the rebuild resurrected a superseded Object as a live name holder")


def test_rebuild_preserves_the_registered_owner_before_adopting_a_legacy_url():
    """An unclaimed raw URL can be adopted, but cannot displace a canonical owner."""
    from contextlib import closing

    from tests.test_15783_skos_type_schemes import _evict_sources
    from tortoise.source_identity import resolve_source

    url = "https://example.com/report"
    ref = url + "?utm_source=b"
    variant = {"id": ref, "url": ref, "canonical_url": None}
    legacy = {"id": url, "url": url, "canonical_url": None}
    registered = {"id": "src_owner", "url": url + "?utm_source=a", "canonical_url": url}
    alias = {**registered, "url": "https://example.com/renamed"}
    other = {**variant, "id": "src_other", "canonical_url": "https://example.com/other"}
    with closing(_projection()) as proj:
        for rows, expected in (
            ((legacy, registered), registered),
            ((registered, legacy), registered),
            ((legacy, alias), alias),
            ((legacy,), legacy),
            ((variant, legacy), legacy),
            ((other, legacy), legacy),
        ):
            view = cp.RecordView(nodes=tuple(cp.node_from_row("Source", row) for row in rows))
            proj.rebuild_from_record(view, confirm_destructive=True)
            resolved = resolve_source(proj.g, ref)
            assert (resolved.id, resolved.url) == (expected["id"], expected["url"])

            # Exercise both a previously adopted address and a fresh restore:
            # warming legacy spellings can change which live rows are canonical.
            evictions = [(False, [expected["url"]]), (True, [expected["url"]])]
            if len(rows) > 1:
                evictions.append((True, [row["url"] for row in rows]))
            for rebuild, evicted in evictions:
                if rebuild:
                    proj.rebuild_from_record(view, confirm_destructive=True)
                _evict_sources(proj, evicted)
                proj.apply({"type": "EventRecorded", "eventKind": "decision", "id": "event", "sourceUrl": ref})
                assert proj.g.ro_query(
                    "MATCH (s:Source)-[:references]->(:Event {eventId:'event'}) RETURN s.id,s.url"
                ).result_set == [[expected["id"], expected["url"]]], (rows, rebuild, evicted)

        # Adopt the lowercase spelling alone. It now outranks the otherwise
        # earlier uppercase spelling, including after the cache loses it.
        upper = "HTTPS://example.com/report"
        alternate = {"id": upper, "url": upper, "canonical_url": None}
        view = cp.RecordView(nodes=tuple(cp.node_from_row("Source", row) for row in (alternate, legacy)))
        proj.rebuild_from_record(view, confirm_destructive=True)
        assert resolve_source(proj.g, url).id == url
        assert resolve_source(proj.g, upper).id == url
        _evict_sources(proj, [url])
        proj.apply({"type": "EventRecorded", "eventKind": "decision", "id": "case", "sourceUrl": upper})
        assert proj.g.ro_query(
            "MATCH (s:Source)-[:references]->(:Event {eventId:'case'}) RETURN s.id,s.url"
        ).result_set == [[url, url]]

        # If the Event itself makes the first choice, the earlier uppercase
        # spelling wins. A later lowercase reference must honor that choice.
        proj.rebuild_from_record(view, confirm_destructive=True)
        for eid, address in (("first", upper), ("second", url)):
            proj.apply({"type": "EventRecorded", "eventKind": "decision", "id": eid, "sourceUrl": address})
            assert proj.g.ro_query(
                "MATCH (s:Source)-[:references]->(:Event {eventId:$eid}) RETURN s.id,s.url",
                params={"eid": eid},
            ).result_set == [[upper, upper]]
            if eid == "first":
                _evict_sources(proj, [upper])
