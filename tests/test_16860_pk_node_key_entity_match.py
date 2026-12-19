"""#16860 — entity lookups match the indexed `node_key`, never unindexed `id`.

Migrations `20261027000001_record_semantic_id_key.sql` (#9881) and
`20261212000001_record_source_id_key.sql` (#15735) moved `public.object`,
`public.subject` and `public.source` primary keys to
`(org_id, graph_id, node_key)` and pinned `node_key = id` by CHECK, leaving
`id` unindexed. PostgreSQL cannot rewrite `id = %s` through the CHECK, so a
lookup on `id` is a full Seq Scan (147 MB live `public.object`, >30s ->
`QueryCanceled`), while `node_key = %s` uses the primary-key index.

These tests pin that endpoint resolution, entity mutations and `EntityKindSet`
emit `node_key = %s` and never a bare unindexed `id = %s`.
"""
from __future__ import annotations

import re

import pytest

from tortoise import record_projection as rp

# `graph_id = %s` contains the substring `id = %s`; a word-boundary check is
# what tells a bare `id` predicate from the tenant coordinate.
_BARE_ID_EQ = re.compile(r"(?<![A-Za-z0-9_])id = %s")


def _assert_node_key_only(sql: str) -> None:
    assert "node_key = %s" in sql, sql
    assert not _BARE_ID_EQ.search(sql), sql


@pytest.mark.parametrize("table,label,edge_type", [
    ("object", "Object", "aboutObject"),
    ("subject", "Subject", "ownedBy"),
    ("source", "Source", "aboutDocument"),
])
def test_entity_linked_endpoint_resolves_on_indexed_node_key(table, label, edge_type):
    assert rp._ENTITY_MATCH_COLUMNS[table] == ("node_key",)
    statements = rp.mutations_for(
        {"type": "EntityLinked", "ts": "T", "id": "p1",
         "source_label": "Point", "source_id": "p1",
         "target_label": label, "target_id": "n1",
         "edge_type": edge_type},
        org_id="o", graph_id="g",
    )
    relations = [s for s in statements if "INSERT INTO public.relation" in s.sql]
    assert len(relations) == 1, [s.sql for s in statements]
    sql = relations[0].sql
    _assert_node_key_only(sql)
    assert (
        f"(SELECT node_key FROM public.{table} WHERE org_id = %s AND "
        f"graph_id = %s AND node_key = %s) tgt"
    ) in sql, sql
    assert "n1" in relations[0].params, relations[0].params


@pytest.mark.parametrize("table,label", [
    ("object", "Object"),
    ("subject", "Subject"),
])
def test_entity_mutated_and_kind_set_match_indexed_node_key(table, label):
    patch = rp.mutations_for(
        {"type": "EntityMutated", "ts": "T", "id": "n1", "label": label,
         "op": "restatus", "state": {"status": "live"}},
        org_id="o", graph_id="g",
    )
    updates = [s for s in patch if s.sql.startswith(f"UPDATE public.{table}")]
    assert len(updates) == 1, [s.sql for s in patch]
    _assert_node_key_only(updates[0].sql)

    delete = rp.mutations_for(
        {"type": "EntityMutated", "ts": "T", "id": "n1", "label": label,
         "op": "delete"},
        org_id="o", graph_id="g",
    )
    touched = [s for s in delete if f"public.{table}" in s.sql]
    assert len(touched) == 2, [s.sql for s in delete]
    for stmt in touched:
        _assert_node_key_only(stmt.sql)

    kind = rp.mutations_for(
        {"type": "EntityKindSet", "entity_label": label, "entity_id": "n1",
         "kindConceptId": "cpt_test_kind"},
        org_id="o", graph_id="g",
    )
    kind_updates = [s for s in kind if s.sql.startswith(f"UPDATE public.{table}")]
    assert len(kind_updates) == 1, [s.sql for s in kind]
    _assert_node_key_only(kind_updates[0].sql)
    kind_relations = [s for s in kind if "INSERT INTO public.relation" in s.sql]
    assert kind_relations, [s.sql for s in kind]
    for stmt in kind_relations:
        assert (
            f"FROM (SELECT node_key FROM public.{table} WHERE org_id = %s "
            f"AND graph_id = %s AND node_key = %s) src"
        ) in stmt.sql, stmt.sql
        assert not _BARE_ID_EQ.search(stmt.sql), stmt.sql


def test_entity_kind_set_for_source_never_matches_unindexed_id():
    statements = rp.mutations_for(
        {"type": "EntityKindSet", "entity_label": "Source", "entity_id": "s1",
         "kindConceptId": "cpt_test_kind"},
        org_id="o", graph_id="g",
    )
    assert statements, "EntityKindSet for Source emitted nothing"
    for stmt in statements:
        if "public.source" in stmt.sql:
            assert not _BARE_ID_EQ.search(stmt.sql), stmt.sql
            assert "node_key" in stmt.sql, stmt.sql
