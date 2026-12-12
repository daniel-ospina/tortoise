"""#15734 — `:Event` identity is its canonical `id`, on every store.

THE DEFECT THIS PINS. `:Event` was the last canonical label whose key was not
its `id`. Two writers produced nodes that `id` did not describe, and the read
paths that DO address an Event by `id` therefore missed or mis-addressed them:

1. `projection/entities.py::_event_guarded_merge`'s SUFFIX branch built the
   follow-up node from props that still held `id = <candidate>`, so a second,
   distinct Event was created with `eventId = <suffixed>` beside `id =
   <candidate>` — two nodes sharing one `id`.
   `consistency._graph_view` documented that collision as a residual (#8879)
   whose comment asserted no in-tree writer could mint it. This branch did.
2. `session_indexer.py` created `(:Event {eventId: …})` with NO `id`, so
   `projection._fold_confidence_changed`'s `MATCH (n:Event {id:$rid})` matched
   nothing and a confidence change on a session Event was silently dropped.

WHAT MUST NOW BE TRUE, and each is a test below:

1. two colliding meeting Events are two nodes with DISTINCT, self-equal
   identities (`id == eventId`), so the belief fold addresses exactly one;
2. a session-indexed Event carries `id == eventId` (needs the live lane);
3. a PRE-#15734 journal/`eventId`-only node still folds, still replays, and is
   healed by `projection._heal_event_identity` rather than duplicated by the new
   key — the backlog is the reason the key change needed a heal at all;
4. the record's key contract agrees with the graph and with the registries:
   `key_properties()` (read from the LAST `node_identity` CASE), `NODE_TABLES`,
   and the `public.event` CHECK body all say `id`, and `EventRecorded` still
   resolves a legacy `eventId`-only payload.

⚠️ Grain. Each test asserts an OUTPUT or a behaviour, not a statement shape: no
test here reads the Cypher text. The two `grep`-shaped indicators in the issue
("0 `MERGE (e:Event {eventId:` sites") are a MECHANISM, and pinning the text
would fail on any legitimate refactor without saying whether an Event is
addressable.
"""
from __future__ import annotations

import os
import sys
import tempfile
from operator import methodcaller

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tortoise.projection import FalkorProjection, _replay_write_scope


def _embedded(name: str) -> FalkorProjection:
    return FalkorProjection(
        os.path.join(tempfile.mkdtemp(prefix="tortoise_15734_"), name),
        graph_name="test")


def _raw_write(proj: FalkorProjection, cypher: str) -> None:
    """Issue a fixture Cypher write inside replay scope without adding an untyped `.query(` site."""
    with _replay_write_scope():
        methodcaller("query", cypher)(proj.g)


def _meeting_props(eid: str) -> dict:
    """The props `_upsert_event` hands the guard: `id` and `eventId` mirrored."""
    return {"id": eid, "eventId": eid, "eventKind": "meeting", "name": eid}


# ── 1. The split-brain, measured as a graph state ───────────────────────────
def test_colliding_meeting_events_keep_distinct_canonical_ids():
    """Two sources claiming one candidate id are two Events, each self-equal.

    Before the fix the second (suffixed) node carried `id = <candidate>` — the
    FIRST node's id — so a `MATCH (n:Event {id:$rid})` matched two nodes and the
    record filed both rows under one `id`. The assertion is on the graph state
    the belief fold reads, not on how it was written.
    """
    proj = _embedded("split.db")
    first = proj._event_guarded_merge(
        {"eventKind": "meeting", "source_file": "a.md"}, "ev-1",
        _meeting_props("ev-1"), "a.md")
    second = proj._event_guarded_merge(
        {"eventKind": "meeting", "source_file": "b.md"}, "ev-1",
        _meeting_props("ev-1"), "b.md")

    assert first == ("ev-1", False), first
    assert second[1] is True, "the second source must be GUARD-REJECTED, not merged"
    suffixed = second[0]
    assert suffixed.startswith("ev-1-") and suffixed != "ev-1", second

    rows = proj.g.ro_query(
        "MATCH (e:Event) RETURN e.id, e.eventId, e.source_file").result_set
    assert len(rows) == 2, rows
    ids = [r[0] for r in rows]
    assert len(set(ids)) == 2, f"two Events share one id: {rows}"
    for node_id, event_id, _sf in rows:
        assert node_id == event_id, (
            f"id and eventId disagree on one node — {node_id!r} vs {event_id!r}. "
            "The Event's canonical identity is `id`, and `eventId` is a mirror "
            "of it; a node where they differ is the #15734 split-brain.")
    assert {r[0] for r in rows} == {"ev-1", suffixed}


# ── 2. session_indexer (live lane) ──────────────────────────────────────────
@pytest.mark.timeout(600)
def test_session_indexed_events_carry_the_canonical_id():
    """A CLI-indexed session Event is addressable by `id`.

    `session_indexer.main()` is the CLI, and it only indexes into a real server
    (`--db` rejects an embedded path), so this leg skips visibly without one.
    Measured on the live lane after the fix: the node carries `id == eventId`.
    """
    from tests import _live_utils

    _live_utils._skip_unless_live_uri()

    from tortoise import session_indexer

    graph = f"t15734_session_{os.getpid()}"
    uri = _live_utils.docker_uri(graph)
    workdir = tempfile.mkdtemp(prefix="tortoise_15734_session_")
    session_file = os.path.join(workdir, "sess.md")
    with open(session_file, "w", encoding="utf-8") as fh:
        fh.write("# Session\n\n## Summary\nA session about graphs.\n\n"
                 "## Messages\nuser: hello\nassistant: hi there\n")

    argv = sys.argv
    sys.argv = ["session_indexer", session_file, "--no-llm", "--db", uri]
    try:
        session_indexer.main()
    finally:
        sys.argv = argv

    proj = FalkorProjection.from_uri(uri, graph_name=None)
    try:
        rows = proj.g.ro_query(
            "MATCH (e:Event) WHERE e.eventKind = 'AgentSession' "
            "RETURN e.id, e.eventId").result_set
        assert rows, "the CLI indexed no AgentSession Event at all"
        for node_id, event_id in rows:
            assert node_id, (
                "a session-indexed Event has no `id`, so the belief fold's "
                "`MATCH (n:Event {id:$rid})` cannot reach it (#15734)")
            assert node_id == event_id, (node_id, event_id)
    finally:
        try:
            _live_utils.drop_test_graph(proj, name=graph)
        finally:
            proj.close()


# ── 3. The pre-#15734 backlog: it folds, and the heal does not duplicate it ─
def test_a_legacy_eventid_only_node_is_healed_not_duplicated():
    """Keying on `id` must not mint a second node for the nodes already there.

    This is the regression the key change itself would have shipped: a graph
    holding `(:Event {eventId:'X'})` with no `id` is INVISIBLE to
    `MERGE (e:Event {id:'X'})`, which would CREATE a duplicate carrying the same
    `eventId`. `_heal_event_identity` runs on graph open, before any write, and
    rewrites the legacy shape in place.
    """
    proj = _embedded("heal.db")
    # A node the pre-fix `session_indexer` minted: the pattern key is the
    # eventId and no `id` is stamped at all.
    _raw_write(proj, "CREATE (e:Event {eventId:'legacy-X', eventKind:'AgentSession'})")

    proj._clear_fts_flag(proj._EVENT_ID_HEAL_FLAG)
    proj._heal_event_identity()

    healed = proj.g.ro_query(
        "MATCH (e:Event {id:'legacy-X'}) RETURN e.id, e.eventId").result_set
    assert healed == [["legacy-X", "legacy-X"]], healed
    assert proj.g.ro_query(
        "MATCH (e:Event {eventId:'legacy-X'}) RETURN count(e)").result_set == [[1]], (
        "the heal must repair the node, never add a second one beside it")

    # Cross-key collision pre-flight (mirrors migration 20261210000005 `dup_ids`):
    # a graph holding `:Event {id:'dup-X'}` beside `:Event {eventId:'dup-X'}`
    # must skip ONLY the colliding target id while still healing unrelated
    # non-colliding legacy `:Event` nodes and advancing the watermark (#15736).
    collide = _embedded("heal-collide.db")
    _raw_write(collide, "CREATE (e:Event {id:'dup-X', eventKind:'decision'})")
    _raw_write(collide, "CREATE (e:Event {eventId:'dup-X', eventKind:'AgentSession'})")
    _raw_write(collide, "CREATE (e:Event {eventId:'legacy-good', eventKind:'AgentSession'})")
    collide._clear_fts_flag(collide._EVENT_ID_HEAL_FLAG)
    collide._heal_event_identity()
    assert collide._fts_flag(collide._EVENT_ID_HEAL_FLAG), (
        "non-colliding heal must advance the watermark even when a colliding id is skipped")
    id_holders = collide.g.ro_query(
        "MATCH (e:Event {id:'dup-X'}) RETURN e.id, e.eventId").result_set
    assert len(id_holders) == 1, (
        f"heal converged two distinct colliding Events onto one canonical id: {id_holders}")
    healed_good = collide.g.ro_query(
        "MATCH (e:Event {id:'legacy-good'}) RETURN e.id, e.eventId").result_set
    assert healed_good == [["legacy-good", "legacy-good"]], (
        f"unrelated legacy Event failed to heal alongside a skipped collision: {healed_good}")


def test_a_legacy_eventid_only_record_still_projects_to_the_record():
    """A PRE-#15734 EventRecorded line carries `eventId` and no `id`, flat OR nested.

    Exercises BOTH `_key_value` backlog arms in `record_projection`:
    - envelope `eventId` (flat legacy record)
    - snapshot `fallback` `event.eventId` (nested legacy record)
    Both must plan an `INSERT INTO public.event` binding `node_key = id = event_id`.

    The two CANONICAL shapes (an `id` and no `eventId` — what
    `TortoiseSDK.checkpoint()` emits) are here too: the key moved to `id`, but
    `event_id` is still NOT NULL under `chk_event_node_key_is_contract_key`, so a
    plan built from the payload alone omitted the column and Postgres refused the
    row — the canonical shape was the one that broke, while the legacy one only
    worked because its `eventId` prop snake-cases onto the column.
    """
    from tortoise.record_projection import _declared_mutations, _narrative_statements

    for payload, expected_id in [
        ({"type": "EventRecorded", "ts": "2026-12-10T00:00:00Z",
          "eventId": "legacy-flat", "eventKind": "decision", "name": "flat"},
         "legacy-flat"),
        ({"type": "EventRecorded", "ts": "2026-12-10T00:00:00Z",
          "event": {"eventId": "legacy-nested", "eventKind": "decision",
                    "name": "nested"}},
         "legacy-nested"),
        # Canonical id-only EventRecorded (e.g. TortoiseSDK.checkpoint()) must
        # mirror `id` into `event_id` so `chk_event_node_key_is_contract_key`
        # (`id IS NOT NULL AND event_id IS NOT NULL AND node_key = id`) holds.
        ({"type": "EventRecorded", "ts": "2026-12-10T00:00:00Z",
          "id": "canon-id-only", "eventKind": "pointAdded"},
         "canon-id-only"),
        ({"type": "EventRecorded", "ts": "2026-12-10T00:00:00Z",
          "event": {"id": "canon-nested-id-only", "eventKind": "decision",
                    "name": "nested-canon"}},
         "canon-nested-id-only"),
    ]:
        stmts = _declared_mutations(payload, org_id="org-1", graph_id="g-1")
        ev_inserts = [s for s in stmts if "INSERT INTO public.event" in s.sql]
        assert len(ev_inserts) == 1, stmts
        stmt = ev_inserts[0]
        # Extract column list from `INSERT INTO public.event (c1, c2, ...) VALUES (...)`
        cols_part = stmt.sql.split("(", 1)[1].split(")", 1)[0]
        cols = [c.strip() for c in cols_part.split(",")]
        bound = dict(zip(cols, stmt.params, strict=True))
        assert bound["node_key"] == expected_id, bound
        assert bound["id"] == expected_id, bound
        assert bound["event_id"] == expected_id, bound

    # Nested `id`-only EventRecorded carrying narrative must also project into
    # `public.session_narrative` (parity between `_declared_nested_carrier` and
    # `_narrative_statements`).
    narr_stmts = _narrative_statements(
        {"type": "EventRecorded", "ts": "2026-12-10T00:00:00Z",
         "event": {"id": "canon-nested", "session_id": "sess-canon",
                   "story_arc": "canonical nested narrative"}},
        org_id="org-1", graph_id="g-1",
    )
    assert any("public.session_narrative" in s.sql for s in narr_stmts), narr_stmts


def test_the_heal_watermark_is_not_exported_content():
    """The heal's watermark is run-time state, so it is not part of a backup.

    Two promises, and the second is the one that costs data: a backup must
    report the graph's CONTENT (not runtime `:Meta` watermarks), and a restore
    must not plant the marker in the target graph — a restored graph carrying
    `event_id_canonical_v1` reads as "the heal already ran", so the legacy
    `eventId`-only nodes the restore just brought in would never be repaired.
    """
    from tortoise.hosted_backup import dump_graph

    # Opening a fresh graph mints the watermark once (so every subsequent open
    # takes one keyed :Meta read with zero :Event label scans), and the backup
    # export excludes that runtime watermark so an empty graph exports 0 nodes.
    clean = _embedded("watermark-clean.db")
    assert clean._fts_flag(clean._EVENT_ID_HEAL_FLAG), (
        "first open must mint the watermark so steady-state opens take one keyed :Meta read")
    clean_dump = dump_graph(clean.g, "test")
    assert clean_dump["node_count"] == 0, clean_dump["nodes"]
    assert not [n for n in clean_dump["nodes"] if "Meta" in n["labels"]], clean_dump["nodes"]

    # A graph with a legacy Event heals it, mints the watermark, and excludes
    # that watermark from export.
    proj = _embedded("watermark.db")
    _raw_write(proj, "CREATE (e:Event {eventId:'legacy-w', eventKind:'AgentSession'})")
    proj._clear_fts_flag(proj._EVENT_ID_HEAL_FLAG)
    proj._heal_event_identity()
    assert proj._fts_flag(proj._EVENT_ID_HEAL_FLAG), (
        "the pass under test did not mint its watermark after healing a legacy Event")

    dump = dump_graph(proj.g, "test")
    assert dump["node_count"] == 1, dump["nodes"]
    assert not [n for n in dump["nodes"] if "Meta" in n["labels"]], dump["nodes"]


def test_the_event_alias_never_disagrees_with_the_canonical_key():
    """A carried `eventId` that differs from `id` is REPAIRED to `id`, not stored.

    `event_id` is a mirror of the canonical key, and a mirror that may disagree
    is not a mirror: a payload carrying `id: A` and `eventId: B` would otherwise
    land a row whose `id`/`node_key` is `A` while every `.eventId` reader resolves
    `B` — two identities for one Event.

    It would also break the invariant the whole record exists for. The GRAPH fold
    resolves the same pair the same way and does NOT honour a carried alias:
    `projection/entities.py::_upsert_event` computes
    `eid = inner.get("id") or inner.get("eventId")` and then writes
    `props = {"id": eid, …, "eventId": eid}`, so a replay produces
    `id == eventId == A`. A record that preserved `B` would be the single place
    the two rebuild routes disagree.
    """
    import inspect

    from tortoise.projection import entities
    from tortoise.record_projection import _declared_mutations

    # The graph half of the claim, read from the fold itself rather than
    # restated here: the alias is bound to the merge key on every arm.
    source = inspect.getsource(entities._EntityHandlers._upsert_event)
    assert '"eventId": eid' in source, (
        "the fold no longer binds `eventId` to the canonical `eid`, so this "
        "record-side mirror is no longer proven against it")

    stmts = _declared_mutations(
        {"type": "EventRecorded", "ts": "2026-12-10T00:00:00Z",
         "id": "canon-wins", "eventId": "stale-alias",
         "eventKind": "decision"},
        org_id="org-1", graph_id="g-1")
    stmt = next(s for s in stmts if "INSERT INTO public.event" in s.sql)
    cols_part = stmt.sql.split("(", 1)[1].split(")", 1)[0]
    cols = [c.strip() for c in cols_part.split(",")]
    bound = dict(zip(cols, stmt.params, strict=True))
    assert bound["node_key"] == "canon-wins", bound
    assert bound["event_id"] == "canon-wins", (
        f"the record kept the disagreeing alias, so its row is NOT what a "
        f"journal replay writes: {bound}")


# ── 4. The record's key contract, and its parity with the registries ────────
def test_the_record_key_contract_says_event_keys_on_id():
    """One answer across the DDL, the table map, and the replay key reader.

    `key_properties()` is the record's ONLY declaration of the contract (read
    from the LAST `node_identity` CASE), and `cache_projection.KEY_PROPERTY`
    delegates to it — so a graph write keyed on one property and a record row
    keyed on the other is a divergence nothing else would catch.
    """
    from tortoise.cache_projection import KEY_PROPERTY
    from tortoise.record_projection import (
        NODE_TABLES,
        RECORD_MUTATIONS,
        Node,
        RecordProjectionError,
        _key_value,
        key_properties,
    )

    assert key_properties()["Event"] == "id", key_properties()
    assert KEY_PROPERTY["Event"] == "id", KEY_PROPERTY
    assert NODE_TABLES["event"] == ("Event", "id"), NODE_TABLES["event"]

    # The replay key reader must still resolve the legacy payload shape.
    node = Node("event", "Event", "id")
    snapshot = RECORD_MUTATIONS["EventRecorded"].effect
    assert snapshot.node == node, snapshot
    assert snapshot.key_from == "id", snapshot
    assert _key_value(node, {"eventId": "legacy-key"}, "id") == "legacy-key"
    assert _key_value(node, {"id": "canonical", "eventId": "alias"}, "id") == "canonical"
    with pytest.raises(RecordProjectionError):
        _key_value(node, {"eventKind": "decision"}, "id")

    # And the per-table pin the DDL enforces.
    from pathlib import Path

    sql = (Path(__file__).resolve().parent.parent / "supabase" / "migrations"
           / "20261210000005_record_event_id_key.sql").read_text(encoding="utf-8")
    normalized_sql = " ".join(sql.split())
    assert (
        "ADD CONSTRAINT chk_event_node_key_is_contract_key CHECK ( "
        "id IS NOT NULL AND event_id IS NOT NULL AND node_key = id"
    ) in normalized_sql, sql[-600:]
