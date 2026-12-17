"""#8653 — Event ``about_entities`` materializes as topic-only about* edges.

An extracted Event carries a loose ``about_entities`` list (entities the event
concerns). It was stored on the record and consumed by the #2729 status fold,
but it never became a graph edge or a Postgres ``public.relation`` row. This
module pins the repaired behaviour at the coarsest sensible grain:

1. **Direct Event door** — ``create_entity("event", ...)`` (and its
   ``_create_event`` relay) resolves ``about_entities`` / ``aboutEntities`` to
   ``aboutSubject`` / ``aboutObject`` edges, keep the #2729 status fold firing,
   never leak the list onto the :Event node, resolve ids/folded spellings, and
   NEVER mint stubs, emit Event→Event, or duplicate an explicit ``aboutObject``.
2. **Session capture** — the decision example from #8653 links the decision
   Event to its subject and BOTH options as topics, while inferring neither
   selection (``selectedIn``/``consideredIn``), agency (``performs`` /
   ``participatesIn``), nor decision conclusion (``#15676``).
3. **Journal + record parity** — every link is emitted as ``EntityLinked``
   after ``EventRecorded`` so JSONL ``rebuild_all`` (including a
   forward-referenced journal) reproduces the live edges and
   ``record_projection.mutations_for`` emits ``INSERT INTO public.relation``.

Run (embedded carve-out)::

    TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest \\
        tests/test_8653_event_about_entities.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import tempfile

from tortoise import record_projection as rp
from tortoise.entity_resolver import apply_entity_merge
from tortoise.sdk import TortoiseSDK

ABOUT_RELS = ("aboutSubject", "aboutObject", "aboutEvent")
NON_TOPIC_RELS = ("selectedIn", "consideredIn", "performs", "participatesIn")


def _fresh_sdk(tmp_path=None) -> TortoiseSDK:
    d = str(tmp_path) if tmp_path is not None else tempfile.mkdtemp()
    return TortoiseSDK(os.path.join(d, "g.db"))


def _event_about_edges(g, event_id: str) -> set[tuple]:
    """(rel, target_labels, target_name, target_id) for an Event's about* edges."""
    rows = g.query(
        "MATCH (e:Event {id:$eid})-[r:aboutSubject|aboutObject|aboutEvent]->(t) "
        "RETURN type(r), labels(t), coalesce(t.name, t.content), "
        "coalesce(t.id, t.eventId)",
        params={"eid": event_id},
    ).result_set
    return {(r[0], tuple(r[1]), r[2], r[3]) for r in rows}


def _journal_records(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def test_direct_create_event_about_entities_and_status_fold(tmp_path) -> None:
    """Direct Event door: #8653 repro, #2729 fold, clean node props, and
    every resolution guard (never mint, folded lookup, merged-pair collapse,
    F6 exact-before-folded precedence, explicit-link dedup, no Event→Event)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        proj = sdk._get_proj()
        g = proj.g

        # ── The #8653 repro + #2729 status fold coexistence ──────────────
        about = sdk.create_entity("object", "ABOUT", objectKind="venture:tranche")
        about_id = about["node"]["id"]
        ev = sdk.create_entity(
            "event", "e", eventKind="venture:disbursement",
            about_entities=["ABOUT"])
        eid = ev["node"]["id"]
        assert g.query(
            "MATCH (e:Event {id:$eid})-[:aboutObject]->"
            "(o:Object {id:$oid}) RETURN count(o)",
            params={"eid": eid, "oid": about_id},
        ).result_set[0][0] == 1, "about_entities was not materialized as an edge"
        assert g.query(
            "MATCH (o:Object {id:$id}) RETURN o.pipelineStageId",
            params={"id": about_id},
        ).result_set[0][0] == "released", (
            "the #2729 pack-declared status fold stopped firing")
        node_props = g.query(
            "MATCH (e:Event {id:$eid}) RETURN e.about_entities, e.aboutEntities",
            params={"eid": eid},
        ).result_set[0]
        assert node_props == [None, None], (
            f"about_entities leaked onto the :Event node: {node_props!r}")

        # CamelCase spelling is accepted and never leaks onto the node.
        ev_camel = sdk.create_entity(
            "event", "camel", eventKind="occurrence",
            aboutEntities=["ABOUT"])
        camel_id = ev_camel["node"]["id"]
        assert _event_about_edges(g, camel_id) == {
            ("aboutObject", ("Object",), "ABOUT", about_id)}
        assert g.query(
            "MATCH (e:Event {id:$eid}) RETURN e.about_entities, e.aboutEntities",
            params={"eid": camel_id},
        ).result_set[0] == [None, None], (
            "camelCase aboutEntities leaked onto the :Event node")

        # ── Mixed targets: Subject, exact/folded Object, id, merged pair ──
        sub = sdk.create_entity(
            "subject", "Compliance Team", subjectKind="core:team")
        sub_id = sub["node"]["id"]
        o_exact = sdk.create_entity(
            "object", "Exact Target", objectKind="core:product")
        exact_id = o_exact["node"]["id"]
        o_fold = sdk.create_entity(
            "object", "Folded Target", objectKind="core:product")
        fold_id = o_fold["node"]["id"]
        o_by_id = sdk.create_entity(
            "object", "Id Target", objectKind="core:product")
        by_id_id = o_by_id["node"]["id"]
        survivor = sdk.create_entity(
            "object", "Survivor Co", objectKind="core:product")
        survivor_id = survivor["node"]["id"]
        candidate = sdk.create_entity(
            "object", "Varient Co", objectKind="core:product")
        candidate_id = candidate["node"]["id"]
        apply_entity_merge(
            sdk, candidate_id=candidate_id, survivor_id=survivor_id,
            method="fuzzy", similarity=0.9)
        sdk.create_entity("event", "Other Event", eventKind="occurrence")

        ev_mixed = sdk.create_entity(
            "event", "mixed", eventKind="occurrence",
            about_entities=[
                "Compliance Team",
                "Exact Target",
                "folded TARGET",
                by_id_id,
                "Varient Co",
                "Ghost Entity",
                "obj-" + "0" * 24,
                "Other Event",
            ])
        mixed_id = ev_mixed["node"]["id"]
        assert g.query(
            "MATCH (s:Subject {name:'Ghost Entity'}) RETURN count(s)"
        ).result_set[0][0] == 0, "an unresolved about_entities name minted a stub"
        mixed = _event_about_edges(g, mixed_id)
        assert mixed == {
            ("aboutSubject", ("Subject",), "Compliance Team", sub_id),
            ("aboutObject", ("Object",), "Exact Target", exact_id),
            ("aboutObject", ("Object",), "Folded Target", fold_id),
            ("aboutObject", ("Object",), "Id Target", by_id_id),
            ("aboutObject", ("Object",), "Survivor Co", survivor_id),
        }, (
            "mixed about_entities resolution differs — expected the five "
            f"resolved targets, got {mixed!r}")
        assert all(t[3] != candidate_id for t in mixed), (
            "a merged-away carrier received the edge instead of its survivor")
        assert g.query(
            "MATCH (e:Event {id:$eid})-[:aboutEvent]->(t) RETURN count(t)",
            params={"eid": mixed_id},
        ).result_set[0][0] == 0, "Event→Event aboutEvent is forbidden (§3.2)"

        # F6: exact Object beats folded Subject.
        sdk.create_entity("subject", "The Team", subjectKind="core:team")
        o_team = sdk.create_entity(
            "object", "the team", objectKind="core:product")
        team_id = o_team["node"]["id"]
        ev_f6 = sdk.create_entity(
            "event", "f6", eventKind="occurrence",
            about_entities=["the team"])
        assert _event_about_edges(g, ev_f6["node"]["id"]) == {
            ("aboutObject", ("Object",), "the team", team_id)}

        # Explicit aboutObject + about_entities naming the same target: ONE edge.
        o_dup = sdk.create_entity(
            "object", "Dup Target", objectKind="core:product")
        dup_id = o_dup["node"]["id"]
        ev_dup = sdk.create_entity(
            "event", "dup", eventKind="occurrence",
            aboutObject=dup_id, about_entities=["Dup Target"])
        assert g.query(
            "MATCH (e:Event {id:$eid})-[:aboutObject]->(o:Object {id:$oid}) "
            "RETURN count(o)",
            params={"eid": ev_dup["node"]["id"], "oid": dup_id},
        ).result_set[0][0] == 1, "explicit aboutObject and about_entities duplicated the edge"
    finally:
        sdk.close()


def test_extract_session_v2_decision_topic_only_no_actor_or_selection(
    monkeypatch, tmp_path,
) -> None:
    """The #8653 owner decision: subject + BOTH options are linked as topics;
    no selection, actor, or decision-conclusion is inferred (#15676)."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    import tortoise.extractor_v2 as ev2

    payload = {
        "entities": [
            {"name": "Acme Corp", "kind": "core:organization"},
            {"name": "Option Alpha", "kind": "core:product"},
            {"name": "Option Beta", "kind": "core:product"},
        ],
        "events": [
            {"id": "ev_decision", "eventKind": "decision",
             "content": "The board chose between alpha and beta.",
             "about_entities": [
                 "Acme Corp", "Option Alpha", "Option Beta"]},
        ],
        "points": [],
        "operators": [],
        "supersessions": [],
    }
    monkeypatch.setattr(
        ev2, "extract_session_v2",
        lambda *a, **k: {"payload": payload, "errors": [], "warnings": []})

    sdk = _fresh_sdk(tmp_path)
    try:
        _extracted, meta = sdk._extract_session_v2(
            [{"role": "user",
              "content": "The board decision considered alpha and beta."}],
            "s-8653", "2026-01-01T00:00:00Z")
        assert meta.get("errors") == [], meta.get("errors")
        g = sdk._get_proj().g

        subjects = g.query(
            "MATCH (e:Event {id:'ev_decision'})-[:aboutSubject]->(s:Subject) "
            "RETURN s.name").result_set
        assert {r[0] for r in subjects} == {"Acme Corp"}, subjects
        objects = g.query(
            "MATCH (e:Event {id:'ev_decision'})-[:aboutObject]->(o:Object) "
            "RETURN o.name").result_set
        assert {r[0] for r in objects} == {"Option Alpha", "Option Beta"}, objects

        # Topic-only, no inference (#8653 + #15676): no selected/considered
        # edge, no actor/participant edge, and the decision stays unconcluded.
        for rel in NON_TOPIC_RELS:
            count = g.query(
                f"MATCH ()-[r:{rel}]->() RETURN count(r)"
            ).result_set[0][0]
            assert count == 0, (
                f"about_entities inferred a {rel} edge ({count}) — must be topic-only")
        ended = g.query(
            "MATCH (e:Event {id:'ev_decision'}) RETURN e.endedAt"
        ).result_set[0][0]
        assert ended is None, (
            f"about_entities concluded the decision (endedAt={ended!r})")
    finally:
        sdk.close()


def test_journal_replay_and_record_projection_parity(tmp_path) -> None:
    """EntityLinked carries the topics durably: JSONL rebuild (including a
    forward-referenced journal) reproduces the edges and the Postgres record
    projection emits public.relation inserts for both rels."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "g.db"), event_log_path=str(journal))
    try:
        proj = sdk._get_proj()
        g = proj.g
        sdk.create_entity("subject", "Acme Corp", subjectKind="core:organization")
        sdk.create_entity("object", "Option Alpha", objectKind="core:product")
        ev = sdk.create_entity(
            "event", "decision", eventKind="decision",
            about_entities=["Acme Corp", "Option Alpha"])
        eid = ev["node"]["id"]

        def snapshot() -> set[tuple]:
            rows = g.query(
                "MATCH (e:Event {id:$eid})-[r:aboutSubject|aboutObject]->(t) "
                "RETURN type(r), labels(t), t.name",
                params={"eid": eid},
            ).result_set
            return {(r[0], tuple(r[1]), r[2]) for r in rows}

        live = snapshot()
        assert live == {
            ("aboutSubject", ("Subject",), "Acme Corp"),
            ("aboutObject", ("Object",), "Option Alpha"),
        }, live

        records = _journal_records(str(journal))
        event_idx = next(
            i for i, r in enumerate(records)
            if r.get("type") == "EventRecorded" and r.get("id") == eid)
        links = [
            (i, r) for i, r in enumerate(records)
            if r.get("type") == "EntityLinked" and r.get("source_id") == eid]
        assert len(links) == 2, f"expected two EntityLinked records, got {links!r}"
        for idx, rec in links:
            assert idx > event_idx, "EntityLinked must follow EventRecorded"
            assert rec["source_label"] == "Event"
            assert rec["edge_type"] in ("aboutSubject", "aboutObject")
            assert rec["target_label"] == (
                "Subject" if rec["edge_type"] == "aboutSubject" else "Object")

        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        assert snapshot() == live, "rebuild_all dropped the Event about* edges"
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        assert snapshot() == live, "replay is not idempotent"

        # Forward-reference order: EventRecorded + EntityLinked sort BEFORE the
        # Subject/Object registrations. The trailing deferred sweep must still
        # fold them.
        journal_lines = journal.read_text(encoding="utf-8").splitlines(True)
        event_lines = [
            line for line in journal_lines
            if line.strip() and (
                '"EventRecorded"' in line or '"EntityLinked"' in line)]
        rest_lines = [
            line for line in journal_lines
            if line.strip() and not (
                '"EventRecorded"' in line or '"EntityLinked"' in line)]
        assert event_lines and rest_lines
        os.remove(journal)
        (events_dir / "a-events.jsonl").write_text(
            "".join(event_lines), encoding="utf-8")
        (events_dir / "b-rest.jsonl").write_text(
            "".join(rest_lines), encoding="utf-8")
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        assert snapshot() == live, (
            "a forward-referenced journal lost the Event about* edges")

        # Postgres record projection: each EntityLinked emits one relation insert.
        rels_seen = set()
        for _idx, rec in links:
            stmts = rp.mutations_for(rec, org_id="o", graph_id="g")
            assert len(stmts) == 1, stmts
            stmt = stmts[0]
            assert stmt.sql.startswith("INSERT INTO public.relation"), stmt.sql
            assert "SELECT node_key FROM public.event" in stmt.sql, stmt.sql
            assert rec["edge_type"] in stmt.params, stmt.params
            assert "Event" in stmt.params, stmt.params
            assert rec["target_label"] in stmt.params, stmt.params
            assert rec["target_id"] in stmt.params, stmt.params
            assert rec["source_id"] in stmt.params, stmt.params
            rels_seen.add(rec["edge_type"])
        assert rels_seen == {"aboutSubject", "aboutObject"}, rels_seen
    finally:
        sdk.close()
