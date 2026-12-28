"""#8653 — Event ``about_entities`` materializes as topic-only about* edges.

An extracted Event carries a loose ``about_entities`` list (entities the event
concerns). It was stored on the record and consumed by the #2729 status fold,
but it never became a graph edge or a Postgres ``public.relation`` row. This
module pins the repaired behaviour at the coarsest sensible grain:

1. **Direct Event door** — ``create_entity("event", ...)`` (and its
   ``_create_event`` relay) resolves ``about_entities`` / ``aboutEntities`` to
   ``aboutObject`` edges, keeps the #2729 status fold firing, never leaks
   ``aboutEntities`` onto the :Event node, resolves ids/folded spellings, skips
   Subject targets per ``#1370-D1`` (F5 exact/fold drop, F6 exact Object
   preserved), and NEVER mints stubs or emits Event→Event. Terminal and
   position-closed targets (status vocabulary, ``isClosed``,
   ``pipelineSlot='terminal'``) are excluded on BOTH the name and id paths.
2. **Session capture** — the decision example from #8653 links the decision
   Event to BOTH Object options via ``aboutObject`` while skipping the
   Subject name per ``#1370-D1``.
3. **Journal + record parity** — every link is emitted as ``EntityLinked``
   after ``EventRecorded`` so JSONL ``rebuild_all`` (including a
   forward-referenced journal) reproduces the live edges and
   ``record_projection.mutations_for`` emits ``INSERT INTO public.relation``.
   The legacy id-less ``:Object`` stub arm is live-only (unjournaled), and the
   truth-store path handles denial-window and post-denial writes with the same
   ``#1370-D1``, multi-Object, and status-aware merge collapse semantics.

Run (embedded carve-out)::

    TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest \\
        tests/test_8653_event_about_entities.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import tempfile

from tortoise import record_projection as rp
from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
from tortoise.entity_resolver import apply_entity_merge
from tortoise.sdk import TortoiseSDK


def _fresh_sdk(tmp_path=None) -> TortoiseSDK:
    d = str(tmp_path) if tmp_path is not None else tempfile.mkdtemp()
    return TortoiseSDK(os.path.join(d, "g.db"))


def _event_about_edges(g, event_id: str) -> set[tuple]:
    """(rel, target_labels, target_name, target_id) for an Event's about* edges."""
    rows = g.ro_query(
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
    """Direct Event door: #8653 repro, #2729 fold, clean node props,
    resolution guards (never mint, folded lookup, merged-pair collapse, no
    Event→Event), and #1370-D1 F5/F6 Subject-skip parity."""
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
        assert g.ro_query(
            "MATCH (e:Event {id:$eid})-[:aboutObject]->"
            "(o:Object {id:$oid}) RETURN count(o)",
            params={"eid": eid, "oid": about_id},
        ).result_set[0][0] == 1, "about_entities was not materialized as an edge"
        assert g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN o.pipelineStageId",
            params={"id": about_id},
        ).result_set[0][0] == "released", (
            "the #2729 pack-declared status fold stopped firing")

        # CamelCase spelling is accepted and never leaks onto the node. Use a
        # fresh live target: the #2729 fold above ended ABOUT on the position
        # axis (`isClosed` / `pipelineSlot='terminal'`), so a second topic
        # link to it is correctly excluded by the canonical liveness predicate.
        camel_target = sdk.create_entity(
            "object", "CAMEL", objectKind="core:product")
        camel_target_id = camel_target["node"]["id"]
        ev_camel = sdk.create_entity(
            "event", "camel", eventKind="occurrence",
            aboutEntities=["CAMEL"])
        camel_id = ev_camel["node"]["id"]
        assert _event_about_edges(g, camel_id) == {
            ("aboutObject", ("Object",), "CAMEL", camel_target_id)}
        # And the folded-away target (position-ended) is NOT linked again.
        ev_dead_reuse = sdk.create_entity(
            "event", "dead-reuse", eventKind="occurrence",
            about_entities=["ABOUT"])
        assert _event_about_edges(g, ev_dead_reuse["node"]["id"]) == set(), (
            "a #2729-folded (position-ended) Object was linked as a topic")
        assert g.ro_query(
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
                sub_id,
                "Exact Target",
                "folded TARGET",
                by_id_id,
                "Varient Co",
                "Ghost Entity",
                "obj-" + "0" * 24,
                "Other Event",
            ])
        mixed_id = ev_mixed["node"]["id"]
        assert g.ro_query(
            "MATCH (s:Subject {name:'Ghost Entity'}) RETURN count(s)"
        ).result_set[0][0] == 0, "an unresolved about_entities name minted a stub"
        mixed = _event_about_edges(g, mixed_id)
        assert mixed == {
            ("aboutObject", ("Object",), "Exact Target", exact_id),
            ("aboutObject", ("Object",), "Folded Target", fold_id),
            ("aboutObject", ("Object",), "Id Target", by_id_id),
            ("aboutObject", ("Object",), "Survivor Co", survivor_id),
        }, (
            "mixed about_entities resolution differs — expected the four "
            f"Object targets (with Subject skipped per #1370-D1), got {mixed!r}")

        # Direct-id lookup (Step A) also collapses a merged carrier to survivor.
        ev_cand_id = sdk.create_entity(
            "event", "cand-by-id", eventKind="occurrence",
            about_entities=[candidate_id])
        assert _event_about_edges(g, ev_cand_id["node"]["id"]) == {
            ("aboutObject", ("Object",), "Survivor Co", survivor_id)}, (
            "Step A direct-id lookup attached to merged carrier vs survivor")

        # #1370-D1 F5 + F6 parity: Subject name skips even a legacy same-named
        # Object and blocks folded Object fallback, while exact Object wins.
        sdk.create_entity("subject", "Alpha Guild", subjectKind="core:team")
        sdk.create_entity("object", "Alpha Guild", objectKind="core:product")
        ev_f5_exact = sdk.create_entity(
            "event", "f5-exact", eventKind="occurrence",
            about_entities=["Alpha Guild"])
        assert _event_about_edges(g, ev_f5_exact["node"]["id"]) == set(), (
            "F5 exact Subject match must drop both aboutSubject and legacy Object")

        sdk.create_entity("subject", "Beta Squad", subjectKind="core:team")
        sdk.create_entity("object", "BETA SQUAD", objectKind="core:product")
        ev_f5_fold = sdk.create_entity(
            "event", "f5-fold", eventKind="occurrence",
            about_entities=["beta squad"])
        assert _event_about_edges(g, ev_f5_fold["node"]["id"]) == set(), (
            "F5 folded Subject match must block folded Object fallback")

        sdk.create_entity("subject", "The Team", subjectKind="core:team")
        o_team = sdk.create_entity(
            "object", "the team", objectKind="core:product")
        team_id = o_team["node"]["id"]
        ev_f6 = sdk.create_entity(
            "event", "f6", eventKind="occurrence",
            about_entities=["the team"])
        assert _event_about_edges(g, ev_f6["node"]["id"]) == {
            ("aboutObject", ("Object",), "the team", team_id)}
    finally:
        sdk.close()


def test_terminal_position_axis_and_idless_and_record_only_branches(
    tmp_path,
) -> None:
    """The claimed liveness and fallback branches are exercised: terminal
    status words, position-axis enders (``isClosed`` / terminal pipeline slot),
    and merged carriers whose survivor is terminal are excluded by name AND
    by id, while the legacy id-less ``:Object`` stub gets a live-only edge."""
    sdk = _fresh_sdk(tmp_path)
    try:
        proj = sdk._get_proj()
        g = proj.g
        dead_obj = sdk.create_entity(
            "object", "Dead Co", objectKind="core:product",
            status="superseded")
        closed_obj = sdk.create_entity(
            "object", "Closed Co", objectKind="core:product")
        proj.g._query(
            "MATCH (o:Object {id:$id}) SET o.isClosed = true",
            params={"id": closed_obj["node"]["id"]})
        slotted_obj = sdk.create_entity(
            "object", "Slotted Co", objectKind="core:product")
        proj.g._query(
            "MATCH (o:Object {id:$id}) SET o.pipelineSlot = 'terminal'",
            params={"id": slotted_obj["node"]["id"]})
        dead_surv = sdk.create_entity(
            "object", "Dead Survivor", objectKind="core:product")
        sdk.update_knowledge(dead_surv["node"]["id"], status="deprecated")
        live_cand = sdk.create_entity(
            "object", "Live Carrier", objectKind="core:product")
        apply_entity_merge(
            sdk, candidate_id=live_cand["node"]["id"],
            survivor_id=dead_surv["node"]["id"],
            method="fuzzy", similarity=0.9)

        # Name path and id path both exclude ended targets and merged
        # carriers whose survivor is terminal (#13724).
        ev = sdk.create_entity(
            "event", "dead topics", eventKind="occurrence",
            about_entities=[
                "Dead Co", "Closed Co", "Slotted Co", "Live Carrier",
                dead_obj["node"]["id"], closed_obj["node"]["id"],
                slotted_obj["node"]["id"], live_cand["node"]["id"],
            ])
        assert _event_about_edges(g, ev["node"]["id"]) == set(), (
            "a terminal/position-ended target or retired survivor received "
            "an about* edge")

        # Legacy id-less :Object stub: live-only edge, no EntityLinked record
        # (the probe writes a raw MERGE, so replay of the edge is not claimed).
        proj.g._query("MERGE (o:Object {name:'Legacy Stub'})")
        ev_stub = sdk.create_entity(
            "event", "idless", eventKind="occurrence",
            about_entities=["Legacy Stub"])
        rows = g.ro_query(
            "MATCH (e:Event {id:$eid})-[:aboutObject]->"
            "(o:Object {name:'Legacy Stub'}) WHERE o.id IS NULL "
            "RETURN count(o)",
            params={"eid": ev_stub["node"]["id"]},
        ).result_set
        assert rows[0][0] == 1, "id-less :Object stub got no aboutObject edge"
    finally:
        sdk.close()


def test_record_only_scope_denial_journals_about_entities(tmp_path) -> None:
    """Truth-store resolution covers denial-window and post-denial writes:
    ``#1370-D1`` Subject skip (including multi-Subject ambiguity), status-aware
    merge collapse, multi-Object same-name attach, and truth-store precedence
    over stale FalkorDB rows."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "g.db"), event_log_path=str(journal))
    try:
        g = sdk._get_proj().g
        sdk.create_entity("subject", "Denied Co", subjectKind="core:organization")
        denied_obj = sdk.create_entity(
            "object", "Denied Obj", objectKind="core:product")
        rec_surv = sdk.create_entity(
            "object", "Rec Survivor", objectKind="core:product")
        rec_surv_id = rec_surv["node"]["id"]
        rec_cand = sdk.create_entity(
            "object", "Rec Variant", objectKind="core:product")
        rec_cand_id = rec_cand["node"]["id"]
        apply_entity_merge(
            sdk, candidate_id=rec_cand_id, survivor_id=rec_surv_id,
            method="fuzzy", similarity=0.9)
        rec_dead_surv = sdk.create_entity(
            "object", "Rec Dead Surv", objectKind="core:product")
        sdk.update_knowledge(rec_dead_surv["node"]["id"], status="deprecated")
        rec_dead_cand = sdk.create_entity(
            "object", "Rec Dead Cand", objectKind="core:product")
        rec_dead_cand_id = rec_dead_cand["node"]["id"]
        apply_entity_merge(
            sdk, candidate_id=rec_dead_cand_id,
            survivor_id=rec_dead_surv["node"]["id"],
            method="fuzzy", similarity=0.9)
        sdk.create_entity("object", "Stale F5", objectKind="core:product")
        stale_end_obj = sdk.create_entity(
            "object", "Stale Ended", objectKind="core:product")
        denial = CacheFoldDenial(
            dimension="derived_layer", used=200, limit=100, allowance=100,
            estimated=False, detail="over cap")
        with cache_fold_denial_scope(denial):
            sdk.create_entity(
                "subject", "Dup Subj", subjectKind="core:team",
                _server_id="dup-subj-1")
            sdk.create_entity(
                "subject", "Dup Subj", subjectKind="core:team",
                _server_id="dup-subj-2")
            sdk.create_entity(
                "object", "Dup Subj", objectKind="core:product")
            sdk.create_entity(
                "object", "Shared Rec Obj", objectKind="core:product",
                _server_id="dup-obj-1")
            sdk.create_entity(
                "object", "Shared Rec Obj", objectKind="core:product",
                _server_id="dup-obj-2")
            sdk.create_entity(
                "subject", "Stale F5", subjectKind="core:team")
            sdk.update_knowledge(
                stale_end_obj["node"]["id"], status="deprecated")
            rec_only_obj = sdk.create_entity(
                "object", "Record Only Obj", objectKind="core:product")
            rec_only_id = rec_only_obj["node"]["id"]
            ev = sdk.create_entity(
                "event", "denied", eventKind="decision", status="live",
                about_entities=[
                    "Denied Co", "Denied Obj", "Dup Subj",
                    "Rec Variant", rec_cand_id,
                    "Rec Dead Cand", rec_dead_cand_id,
                    "Shared Rec Obj",
                ])
        eid = ev["node"]["id"]
        assert _event_about_edges(g, eid) == set(), (
            "the record-only arm wrote a live about* edge")
        records = _journal_records(str(journal))
        links = [
            r for r in records
            if r.get("type") == "EntityLinked" and r.get("source_id") == eid]
        assert [(r["edge_type"], r["target_id"]) for r in links] == [
            ("aboutObject", denied_obj["node"]["id"]),
            ("aboutObject", rec_surv_id),
            ("aboutObject", "dup-obj-1"),
            ("aboutObject", "dup-obj-2"),
        ], links

        # Denial has lifted (scope_denial is None, unprojected writes remain):
        # truth-store precedence beats stale FalkorDB rows (F5 Subject shadow
        # and record-only retirement by name and id), pre-denial live objects
        # still write live immediately, and record-only objects emit
        # EntityLinked durably.
        ev_post_stale = sdk.create_entity(
            "event", "post-denial-stale", eventKind="decision",
            about_entities=[
                "Stale F5", "Stale Ended", stale_end_obj["node"]["id"],
                "Denied Obj",
            ])
        post_stale_eid = ev_post_stale["node"]["id"]
        assert _event_about_edges(g, post_stale_eid) == {
            ("aboutObject", ("Object",), "Denied Obj", denied_obj["node"]["id"]),
        }, "stale FalkorDB state shadowed truth-store F5/liveness checks"
        post_stale_links = [
            (r["edge_type"], r["target_id"])
            for r in _journal_records(str(journal))
            if r.get("type") == "EntityLinked"
            and r.get("source_id") == post_stale_eid
        ]
        assert post_stale_links == [
            ("aboutObject", denied_obj["node"]["id"])], post_stale_links

        ev_post_name = sdk.create_entity(
            "event", "post-denial-name", eventKind="decision",
            about_entities=["Record Only Obj"])
        ev_post_id = sdk.create_entity(
            "event", "post-denial-id", eventKind="decision",
            about_entities=[rec_only_id])
        post_name_eid = ev_post_name["node"]["id"]
        post_id_eid = ev_post_id["node"]["id"]
        post_links = {
            (r["source_id"], r["edge_type"], r["target_id"])
            for r in _journal_records(str(journal))
            if r.get("type") == "EntityLinked"
            and r.get("source_id") in (post_name_eid, post_id_eid)
        }
        assert post_links == {
            (post_name_eid, "aboutObject", rec_only_id),
            (post_id_eid, "aboutObject", rec_only_id),
        }, (
            "record-only target after denial lifted lost its durable "
            f"EntityLinked record: {post_links!r}")

        sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
        assert _event_about_edges(g, eid) == {
            ("aboutObject", ("Object",), "Denied Obj", denied_obj["node"]["id"]),
            ("aboutObject", ("Object",), "Rec Survivor", rec_surv_id),
            ("aboutObject", ("Object",), "Shared Rec Obj", "dup-obj-1"),
            ("aboutObject", ("Object",), "Shared Rec Obj", "dup-obj-2"),
        }
        assert _event_about_edges(g, post_stale_eid) == {
            ("aboutObject", ("Object",), "Denied Obj", denied_obj["node"]["id"]),
        }
        assert _event_about_edges(g, post_name_eid) == {
            ("aboutObject", ("Object",), "Record Only Obj", rec_only_id),
        }
        assert _event_about_edges(g, post_id_eid) == {
            ("aboutObject", ("Object",), "Record Only Obj", rec_only_id),
        }
    finally:
        sdk.close()


def test_extract_session_v2_decision_topic_only_no_actor_or_selection(
    monkeypatch, tmp_path,
) -> None:
    """The #8653 owner decision: BOTH Object options are linked as topics, and
    the Subject is skipped per #1370-D1 parity with the hosted Event resolver."""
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
        sdk._extract_session_v2(
            [{"role": "user",
              "content": "The board decision considered alpha and beta."}],
            "s-8653", "2026-01-01T00:00:00Z")
        g = sdk._get_proj().g

        edges = g.ro_query(
            "MATCH (e:Event {id:'ev_decision'})-[r:aboutSubject|aboutObject]->(t) "
            "RETURN type(r), t.name"
        ).result_set
        assert {(r[0], r[1]) for r in edges} == {
            ("aboutObject", "Option Alpha"),
            ("aboutObject", "Option Beta"),
        }, edges
    finally:
        sdk.close()


def test_journal_replay_and_record_projection_parity(tmp_path) -> None:
    """EntityLinked carries ``aboutObject`` topics durably (#1370-D1 skips the
    Subject): JSONL rebuild (including a forward-referenced journal) reproduces
    the live edges and Postgres record projection emits ``public.relation``."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "g.db"), event_log_path=str(journal))
    try:
        proj = sdk._get_proj()
        g = proj.g
        sdk.create_entity("subject", "Acme Corp", subjectKind="core:organization")
        alpha = sdk.create_entity("object", "Option Alpha", objectKind="core:product")
        beta = sdk.create_entity("object", "Option Beta", objectKind="core:product")
        ev = sdk.create_entity(
            "event", "decision", eventKind="decision",
            about_entities=["Acme Corp", "Option Alpha", "Option Beta"])
        eid = ev["node"]["id"]

        def snapshot() -> set[tuple]:
            rows = g.ro_query(
                "MATCH (e:Event {id:$eid})-[r:aboutSubject|aboutObject]->(t) "
                "RETURN type(r), labels(t), t.name",
                params={"eid": eid},
            ).result_set
            return {(r[0], tuple(r[1]), r[2]) for r in rows}

        live = snapshot()
        assert live == {
            ("aboutObject", ("Object",), "Option Alpha"),
            ("aboutObject", ("Object",), "Option Beta"),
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
            assert rec["edge_type"] == "aboutObject"
            assert rec["target_label"] == "Object"

        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        assert snapshot() == live, "rebuild_all dropped the Event aboutObject edges"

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
        os.remove(journal)
        (events_dir / "a-events.jsonl").write_text(
            "".join(event_lines), encoding="utf-8")
        (events_dir / "b-rest.jsonl").write_text(
            "".join(rest_lines), encoding="utf-8")
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        assert snapshot() == live, (
            "a forward-referenced journal lost the Event aboutObject edges")

        # Postgres record projection: each EntityLinked emits one relation insert.
        targets_seen = set()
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
            targets_seen.add(rec["target_id"])
        assert targets_seen == {
            alpha["node"]["id"], beta["node"]["id"]}, targets_seen
    finally:
        sdk.close()
