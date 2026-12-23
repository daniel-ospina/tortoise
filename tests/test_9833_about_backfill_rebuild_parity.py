"""#9833: about* edges minted through the live about door survive both rebuild routes.

`TortoiseSDK.backfill_about_entities` — the method #9833 was filed against —
was deleted by #4282 (2026-10-27) before any fix landed. The surviving live
equivalent is a Point created with `aboutEntities=[...]`: it used to store the
snapshot prop and derive the `about*` edges only on rebuild (live != rebuild).
It now mints them through the canonical `create_about_edge` producer, which
journals `DirectEdgeCreated` with `source_label`/`target_label` — the same
carrier `record_projection` materialises as `public.relation` rows.

Pinned here:
* live mint -> journal rebuild restores aboutSubject/aboutObject/aboutEvent/
  aboutDocument (including the canonical `:Source` document target);
* the emitted descriptors project to relation rows for all four;
* repeat create / repeat rebuild stay idempotent (no duplicate edges, no journal
  growth); an empty `aboutEntities` list writes nothing.
"""
from __future__ import annotations

import json

from tortoise import record_projection
from tortoise.sdk import TortoiseSDK

_TARGETS = (
    ("Subject", "SubjectAdded", {"name": "About Subject 9833", "subjectKind": "org"}),
    ("Object", "ObjectRegistered", {"name": "About Object 9833", "objectKind": "product"}),
    ("Event", "EventRecorded", {"eventKind": "meeting", "name": "About Event 9833"}),
    ("Source", "DocumentCreated", {"title": "About Document 9833", "documentKind": "page"}),
)


def _records(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _direct(path) -> list[dict]:
    return [r for r in _records(path) if r.get("type") == "DirectEdgeCreated"]


def _about_edges(sdk, pid: str) -> set[tuple[str, str]]:
    rows = sdk._get_proj().g.query(
        "MATCH (p:Point {id:$p})-[r]->(t) "
        "WHERE type(r) STARTS WITH 'about' "
        "RETURN type(r), labels(t)[0], ID(t) ORDER BY type(r)",
        params={"p": pid},
    ).result_set
    return {(row[0], row[1]) for row in rows}


def _world(sdk):
    """One node of each about* target label, plus the names the cascade resolves."""
    subj = sdk._create_subject("About Subject 9833", "org")
    obj = sdk._create_object("About Object 9833", "product")
    ev = sdk._create_event("About Event 9833", "meeting")
    doc = sdk._create_document("About Document 9833", documentKind="page")
    return {
        "Subject": subj["id"],
        "Object": obj["id"],
        "Event": ev.get("eventId") or ev.get("id"),
        "Source": doc.get("id") or doc.get("url"),
    }


def test_point_about_entities_mint_survives_rebuild_and_record_projection(tmp_path):
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "live.db"), event_log_path=str(journal))
    try:
        sdk._test_guard = lambda: None
        targets = _world(sdk)
        res = sdk.create_entity(
            "point", "about backfill claim 9833",
            aboutEntities=[
                "About Subject 9833", "About Object 9833",
                "About Event 9833", "About Document 9833",
            ],
        )
        pid = res["node"]["id"]
        assert _about_edges(sdk, pid) == {
            ("aboutSubject", "Subject"),
            ("aboutObject", "Object"),
            ("aboutEvent", "Event"),
            ("aboutDocument", "Source"),
        }, "the live about* mint did not produce all four edges"

        descriptors = _direct(journal)
        assert sorted(r["edge_type"] for r in descriptors) == [
            "aboutDocument", "aboutEvent", "aboutObject", "aboutSubject",
        ], descriptors
        by_rel = {r["edge_type"]: r for r in descriptors}
        for rel, label in (
            ("aboutSubject", "Subject"), ("aboutObject", "Object"),
            ("aboutEvent", "Event"), ("aboutDocument", "Source"),
        ):
            rec = by_rel[rel]
            assert (rec["source_label"], rec["target_label"]) == ("Point", label)
            assert rec["src"] == pid and rec["tgt"] == targets[label]
            # store-free record projection: one relation INSERT resolving both
            # endpoint tables, including Source -> public.source.
            stmts = record_projection.mutations_for(
                rec, org_id="o", graph_id="g",
                columns=record_projection.table_columns(),
                refused=record_projection.refused_props_names(),
            )
            rel_stmts = [s for s in stmts if "INSERT INTO public.relation" in s.sql]
            assert len(rel_stmts) == 1, (rel, [s.sql for s in stmts])
            assert rel in rel_stmts[0].params
            assert "FROM public.point" in rel_stmts[0].sql
            assert f"FROM public.{label.lower()}" in rel_stmts[0].sql, rel_stmts[0].sql
    finally:
        sdk.close()

    # journal rebuild from the same stream into a fresh graph
    rebuilt = TortoiseSDK(str(tmp_path / "rebuilt.db"), event_log_path=str(journal))
    try:
        rebuilt._test_guard = lambda: None
        rebuilt._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _about_edges(rebuilt, pid) == {
            ("aboutSubject", "Subject"),
            ("aboutObject", "Object"),
            ("aboutEvent", "Event"),
            ("aboutDocument", "Source"),
        }, "rebuild_all lost an about* edge minted live"

        # repeat rebuild is idempotent and never extends the journal it replays
        lines = len(journal.read_text().splitlines())
        rebuilt._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert len(journal.read_text().splitlines()) == lines
        assert _about_edges(rebuilt, pid) == {
            ("aboutSubject", "Subject"),
            ("aboutObject", "Object"),
            ("aboutEvent", "Event"),
            ("aboutDocument", "Source"),
        }
    finally:
        rebuilt.close()


def test_repeat_create_and_empty_about_entities_write_nothing_new(tmp_path):
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "g.db"), event_log_path=str(journal))
    try:
        sdk._test_guard = lambda: None
        _world(sdk)
        names = ["About Subject 9833", "About Subject 9833", "About Object 9833"]
        first = sdk.create_entity(
            "point", "idempotent about claim 9833", key="about-9833-idem",
            aboutEntities=names,
        )
        pid = first["node"]["id"]
        assert len(_direct(journal)) == 2, "duplicate names minted duplicate records"
        # same key/content -> dedup fold; no new carrier and no duplicate edge
        sdk.create_entity(
            "point", "idempotent about claim 9833", key="about-9833-idem",
            aboutEntities=names,
        )
        assert len(_direct(journal)) == 2
        assert _about_edges(sdk, pid) == {
            ("aboutSubject", "Subject"), ("aboutObject", "Object"),
        }
        dup = sdk._get_proj().g.query(
            "MATCH (p:Point {id:$p})-[r]->() WHERE type(r) STARTS WITH 'about' "
            "RETURN type(r), count(r)",
            params={"p": pid},
        ).result_set
        assert sorted((r[0], r[1]) for r in dup) == [
            ("aboutObject", 1), ("aboutSubject", 1),
        ], dup

        # empty list: no about* edges and no carrier
        before = len(_direct(journal))
        empty = sdk.create_entity(
            "point", "no about claim 9833", aboutEntities=[],
        )
        assert _about_edges(sdk, empty["node"]["id"]) == set()
        assert len(_direct(journal)) == before
    finally:
        sdk.close()
