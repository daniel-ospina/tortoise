"""Hosted backup pipeline tests (#305) — encryption, logical dump/restore,
R2 storage (real + fake-boto3), retention pruning, integrity + tenant-isolation
failure paths.

Product-ization of the RDB-first restore (#171): the hosted platform backs up
the COMPLETE team graph (any writer — SDK, MCP, connectors), not just events.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from tortoise.hosted_backup import (
    _LIST_MANIFEST_MAX_INFLIGHT,
    _STORAGE_MAX_POOL_CONNECTIONS,
    DUMP_FORMAT,
    LockVerificationError,
    MemoryStorage,
    R2Storage,
    RestoreVerificationError,
    StorageUnavailable,
    _delete_backup_objects,
    _validate_archive_prefix,
    create_backup,
    decrypt_backup,
    dump_graph,
    effective_lock_seconds,
    encrypt_backup,
    fetch_r2_bucket_lock_rules,
    list_backups,
    mirror_backup,
    prune_backups,
    restore_backup,
    restore_graph,
    verify_bucket_lock,
)
from tortoise.projection import FalkorProjection


def _make_proj(tmpdir: str, name: str = "t.db") -> FalkorProjection:
    return FalkorProjection(os.path.join(tmpdir, name))


def _seed(g, n: int = 5) -> None:
    """Seed a graph with Points (incl. operators), Subjects, and edges."""
    for i in range(n):
        g.query(
            "CREATE (p:Point {id:$id, content:$c, pointKind:$k})",
            params={"id": f"pt-{i}", "c": f"content {i}", "k": "claim"},
        )
    for i in range(n - 1):
        g.query(
            "MATCH (a:Point {id:$a}), (b:Point {id:$b}) CREATE (a)-[:IMPL {weight:0.8}]->(b)",
            params={"a": f"pt-{i}", "b": f"pt-{i+1}"},
        )
    g.query("CREATE (s:Subject {id:'subj-1', name:'S1'})")
    g.query(
        "MATCH (p:Point {id:'pt-0'}), (s:Subject {id:'subj-1'}) "
        "CREATE (p)-[:ABOUT {kind:'subject'}]->(s)"
    )


def _freeze_clock(monkeypatch, fixed: datetime | None = None) -> None:
    """Pin the module's clock so date-sensitive tests are run-date independent."""
    from tortoise import hosted_backup as hb

    fixed = fixed or datetime(2026, 8, 7, 12, 0, 0, tzinfo=timezone.utc)  # noqa: UP017

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr(hb, "datetime", _FixedDatetime)


def _make_key() -> bytes:
    return os.urandom(32)


def _set_env_key(monkeypatch) -> str:
    raw = base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("TORTOISE_BACKUP_KEY", raw)
    return raw


def _node_key(n: dict) -> tuple:
    """Stable node identity for edge comparisons (labels + props, no ids)."""
    return (tuple(sorted(n["labels"])), tuple(sorted(n["props"].items())))


def _norm_nodes(nodes: list[dict]) -> list[dict]:
    """Normalize dump nodes for comparison (labels + props, no internal ids)."""
    return sorted(
        ({"labels": sorted(n["labels"]), "props": dict(n["props"])} for n in nodes),
        key=lambda n: (n["labels"], str(sorted(n["props"].items()))),
    )


def _norm_edges(edges: list[dict], nodes: list[dict]) -> list[tuple]:
    """Normalize dump edges with endpoints resolved to stable node keys.

    Catches rewiring bugs (edge endpoints) that type+props-only comparison
    would miss (all IMPL edges carry identical props). Fails loudly on key
    collisions — identical-label+props nodes would make endpoint comparison
    ambiguous, silently losing detection power.
    """
    key = {n["dump_id"]: _node_key(n) for n in nodes}
    assert len(key) == len(nodes), "node key collision — endpoint comparison ambiguous"
    return sorted(
        (key[e["src"]], key[e["dst"]], e["type"], tuple(sorted(e["props"].items())))
        for e in edges
    )


# ── encryption ───────────────────────────────────────────────────────────────


def test_encrypt_decrypt_roundtrip():
    key = _make_key()
    payload = b"hello graph"
    blob = encrypt_backup(payload, key=key)
    assert decrypt_backup(blob, key=key) == payload


def test_decrypt_tamper_detected():
    key = _make_key()
    blob = bytearray(encrypt_backup(b"secret", key=key))
    blob[-1] ^= 0xFF
    with pytest.raises(ValueError, match="tampered|wrong key"):  # noqa: RUF043
        decrypt_backup(bytes(blob), key=key)


def test_decrypt_wrong_key():
    blob = encrypt_backup(b"secret", key=_make_key())
    with pytest.raises(ValueError, match="tampered|wrong key"):  # noqa: RUF043
        decrypt_backup(blob, key=_make_key())


def test_decrypt_bad_magic():
    with pytest.raises(ValueError, match="bad magic"):
        decrypt_backup(b"not-a-tortoise-blob", key=_make_key())


def test_decrypt_truncated_blob():
    blob = encrypt_backup(b"x", key=_make_key())
    with pytest.raises(ValueError, match="bad magic|truncated"):  # noqa: RUF043
        decrypt_backup(blob[:4], key=_make_key())


def test_key_required_from_env(monkeypatch):
    monkeypatch.delenv("TORTOISE_BACKUP_KEY", raising=False)
    with pytest.raises(RuntimeError, match="TORTOISE_BACKUP_KEY"):
        encrypt_backup(b"x", key=None)
    with pytest.raises(RuntimeError, match="TORTOISE_BACKUP_KEY"):
        decrypt_backup(encrypt_backup(b"x", key=_make_key()), key=None)


def test_key_must_be_32_bytes(monkeypatch):
    monkeypatch.setenv("TORTOISE_BACKUP_KEY", base64.b64encode(b"short").decode())
    with pytest.raises(RuntimeError, match="32 bytes"):
        encrypt_backup(b"x", key=None)


def test_malformed_key_not_echoed(monkeypatch):
    """#2796 review (security, third site): a malformed key is secret material.

    The pre-fix message emitted ``raw[:8]``; the fix emits a non-reversible
    fingerprint. Assert on the 8-char prefix (asserting the full value would
    pass vacuously) and pin the fingerprint so a placeholder also fails.
    """
    monkeypatch.setenv("TORTOISE_BACKUP_KEY", "not-base64!!")
    with pytest.raises(RuntimeError, match="base64") as exc:
        encrypt_backup(b"x", key=None)
    assert "not-base" not in str(exc.value)
    assert hashlib.sha256(b"not-base64!!").hexdigest()[:8] in str(exc.value)


# ── logical dump / restore ───────────────────────────────────────────────────


def test_dump_restore_roundtrip_preserves_content():
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        dump = dump_graph(proj.g, graph_name="tortoise")
        assert dump["format"] == DUMP_FORMAT
        assert dump["node_count"] == 6  # 5 points + 1 subject
        assert dump["edge_count"] == 5  # 4 IMPL + 1 ABOUT
        proj.close()

        proj2 = _make_proj(tmp, "t2.db")
        counts = restore_graph(proj2.g, dump)
        assert counts == {"nodes": 6, "edges": 5}
        # Full content equality incl. edge endpoints: re-dump the restored
        # graph and compare every node label/prop and edge src/dst/type/prop.
        dump2 = dump_graph(proj2.g, graph_name="tortoise2")
        assert _norm_nodes(dump2["nodes"]) == _norm_nodes(dump["nodes"])
        assert _norm_edges(dump2["edges"], dump2["nodes"]) == _norm_edges(
            dump["edges"], dump["nodes"]
        )
        # explicit wiring check (endpoint-level, beyond the multiset)
        target = proj2.g.query(
            "MATCH (a:Point {id:'pt-0'})-[:IMPL]->(b) RETURN b.id"
        ).result_set
        assert target[0][0] == "pt-1"
        # edge props survive
        weight = proj2.g.query(
            "MATCH (a)-[r:IMPL]->() WHERE a.id='pt-0' RETURN r.weight"
        ).result_set
        assert weight[0][0] == 0.8
        proj2.close()


def test_dump_restore_rich_props_multilabel_isolated_node():
    """Boundaries: multi-label nodes, int/bool/list/null props, isolated node."""
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        proj.g.query(
            "CREATE (r:Point:Source {id:'r1', count:42, active:true, tags:['a','b'], note:null})"
        )
        proj.g.query("CREATE (iso:Object {id:'iso'})")  # isolated: no edges
        dump = dump_graph(proj.g, graph_name="tortoise")
        assert dump["node_count"] == 2
        assert dump["edge_count"] == 0
        proj.close()

        proj2 = _make_proj(tmp, "t2.db")
        assert restore_graph(proj2.g, dump) == {"nodes": 2, "edges": 0}
        dump2 = dump_graph(proj2.g, graph_name="tortoise2")
        assert _norm_nodes(dump2["nodes"]) == _norm_nodes(dump["nodes"])
        assert proj2.g.query("MATCH (n:Point:Source) RETURN count(n)").result_set[0][0] == 1
        assert proj2.g.query("MATCH (n:Object {id:'iso'}) RETURN count(n)").result_set[0][0] == 1
        props = proj2.g.query("MATCH (n {id:'r1'}) RETURN properties(n)").result_set
        assert props[0][0]["count"] == 42
        assert props[0][0]["active"] is True
        assert props[0][0]["tags"] == ["a", "b"]
        # null prop round-trips faithfully (sentinel distinguishes absent vs None)
        _MISSING = object()
        src_note = [n for n in dump["nodes"] if n["props"].get("id") == "r1"][0]["props"].get("note", _MISSING)  # noqa: RUF015
        assert props[0][0].get("note", _MISSING) == src_note
        proj2.close()


def test_empty_graph_dump_restore():
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        dump = dump_graph(proj.g, graph_name="tortoise")
        assert dump["node_count"] == 0
        assert dump["edge_count"] == 0
        proj.close()

        proj2 = _make_proj(tmp, "t2.db")
        assert restore_graph(proj2.g, dump) == {"nodes": 0, "edges": 0}
        assert proj2.g.query("MATCH (n) WHERE NOT n:Meta RETURN count(n)").result_set[0][0] == 0
        proj2.close()


# ── #3902: the event-log counter survives the backup boundary ────────────
# Embedded-lane parity for tests/test_restore_seq_3902.py (the docker-lane
# full-pipeline regression). ``dump_graph`` excludes the :GraphEventMeta
# label (#1625), so its ``last_seq`` counter must be carried as the top-level
# ``event_meta`` block — otherwise a restore rebuilds the :GraphEvent log and
# ``next_seq`` hands out a colliding seq 1.


class _GProj:
    """event_store's next_seq/append_event read only ``proj.g``."""

    def __init__(self, g):
        self.g = g


def _seed_event_log(proj, n: int = 3) -> None:
    """Emit ``n`` events through the REAL next_seq/append_event path, so
    ``last_seq`` lands exactly as in production."""
    from tortoise.event_store import append_event, next_seq

    for i in range(n):
        seq = next_seq(proj)
        append_event(proj, seq, "test.event", {"i": i},
                     f"ev-{i}-{os.urandom(4).hex()}")


def test_dump_carries_event_meta_and_restore_preserves_counter():
    """Acceptance 1 (#3902): a new dump carries the counter and the restored
    graph continues the seq at max(restored seq) + 1."""
    from tortoise.event_store import next_seq

    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed_event_log(proj, 3)
        dump = dump_graph(proj.g, graph_name="tortoise")
        assert dump["event_meta"] == {"last_seq": 3, "first_seq": 1}
        # #1625 stays in force: the counter node is NOT in the node set.
        assert dump["node_count"] == 3  # the three :GraphEvent nodes only
        assert all("GraphEventMeta" not in n["labels"] for n in dump["nodes"])
        proj.close()

        proj2 = _make_proj(tmp, "t2.db")
        assert restore_graph(proj2.g, dump) == {"nodes": 3, "edges": 0}
        row = proj2.g.query(
            "MATCH (m:GraphEventMeta) RETURN m.last_seq, m.first_seq"
        ).result_set
        assert row == [[3, 1]]
        assert next_seq(proj2) == 4  # max(restored seq) + 1, not a colliding 1
        proj2.close()


def test_restore_old_dump_without_event_meta_rederives_counter():
    """Acceptance 3 (#3902): a pre-fix artifact (no counter) must re-derive
    the watermark from the restored log. Revert the re-derivation and this
    returns 1 over a restored log holding seq 1."""
    from tortoise.event_store import next_seq

    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed_event_log(proj, 3)
        dump = dump_graph(proj.g, graph_name="tortoise")
        dump.pop("event_meta", None)  # simulate every backup written before #3902
        proj.close()

        proj2 = _make_proj(tmp, "t2.db")
        restore_graph(proj2.g, dump)
        seqs = [int(r[0]) for r in proj2.g.query(
            "MATCH (e:GraphEvent) RETURN e.seq ORDER BY e.seq").result_set]
        assert seqs == [1, 2, 3]
        row = proj2.g.query(
            "MATCH (m:GraphEventMeta) RETURN m.last_seq, m.first_seq"
        ).result_set
        assert row == [[3, 1]]
        assert next_seq(proj2) == 4
        proj2.close()


def test_restore_backup_swap_preserves_counter(monkeypatch):
    """Acceptance 4 (#3902): the counter written into the temp graph is
    carried by GRAPH.COPY temp→live, so the LIVE graph continues the seq."""
    from tortoise.event_store import next_seq

    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed_event_log(proj, 3)
        registry = proj.db.select_graph("registry_tortoise")
        store = MemoryStorage()
        manifest = create_backup(
            proj, registry, store, org_id="team_3902", graph_name="tortoise")
        dump_key = next(
            k for k in store.list("backups/team_3902/")
            if k.endswith("dump.enc")
        )

        restore_backup(
            proj.db, registry, store, dump_key,
            org_id="team_3902", graph_name="tortoise",
        )
        live = proj.db.select_graph("tortoise")
        assert next_seq(_GProj(live)) == 4
        proj.close()
        assert manifest["graph_name"] == "tortoise"


def test_restore_rejects_bad_format_and_labels():
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        with pytest.raises(ValueError, match="Unsupported dump format"):
            restore_graph(proj.g, {"format": "nope", "nodes": []})
        with pytest.raises(ValueError, match="Unsupported dump format"):
            restore_graph(proj.g, [])  # non-dict dump
        with pytest.raises(ValueError, match="Unsafe graph label"):
            restore_graph(proj.g, {
                "format": DUMP_FORMAT,
                "nodes": [{"dump_id": 1, "labels": ["Point; DROP"], "props": {}}],
                "edges": [],
            })
        with pytest.raises(ValueError, match="missing dump_id"):
            restore_graph(proj.g, {
                "format": DUMP_FORMAT,
                "nodes": [{"labels": ["Point"], "props": {}}],
                "edges": [],
            })
        with pytest.raises(ValueError, match="Malformed dump edge"):
            restore_graph(proj.g, {
                "format": DUMP_FORMAT,
                "nodes": [{"dump_id": 1, "labels": ["Point"], "props": {}},
                           {"dump_id": 2, "labels": ["Point"], "props": {}}],
                "edges": [{"src": 1, "dst": 2, "props": {}}],  # no type
            })
        with pytest.raises(ValueError, match="Unsafe graph label"):
            restore_graph(proj.g, {
                "format": DUMP_FORMAT,
                "nodes": [{"dump_id": 1, "labels": ["Point"], "props": {}},
                           {"dump_id": 2, "labels": ["Point"], "props": {}}],
                "edges": [{"src": 1, "dst": 2, "type": "IMPL; DROP", "props": {}}],
            })
        with pytest.raises(ValueError, match="reserved property"):
            restore_graph(proj.g, {
                "format": DUMP_FORMAT,
                "nodes": [{"dump_id": 1, "labels": ["Point"], "props": {"__dump_id": "user-value"}}],
                "edges": [],
            })
        proj.close()


def test_restore_rejects_dangling_edge():
    """A dump whose edge references a missing node must fail loudly — never a
    silent partial restore."""
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        dump = {
            "format": DUMP_FORMAT,
            "nodes": [{"dump_id": 1, "labels": ["Point"], "props": {"id": "p1"}}],
            "edges": [{"src": 1, "dst": 99, "type": "IMPL", "props": {}}],
        }
        with pytest.raises(ValueError, match="Edge restore incomplete"):
            restore_graph(proj.g, dump)
        proj.close()


# ── pipeline (MemoryStorage) ─────────────────────────────────────────────────


@pytest.mark.parametrize("legacy", [False, True], ids=["stream", "legacy"])
def test_create_backup_list_and_restore_swap(monkeypatch, legacy):
    from tortoise import hosted_backup as hb

    monkeypatch.setattr(hb, "_DUMP_PAGE_SIZE", 2)
    monkeypatch.setattr(hb, "_BACKUP_CHUNK_SIZE", 64)
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        source_dump = dump_graph(proj.g, graph_name="tortoise")
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")

        store = MemoryStorage()
        manifest = create_backup(
            proj, registry, store, org_id="team_x", graph_name="tortoise"
        )
        assert manifest["node_count"] == 6
        assert manifest["edge_count"] == 5
        assert manifest["org_id"] == "team_x"
        assert manifest["graph_name"] == "tortoise"
        assert manifest["backup_id"].startswith("team_x/")
        # both objects uploaded
        objs = store.list("backups/team_x/")
        assert any(k.endswith("dump.enc") for k in objs)
        assert any(k.endswith("manifest.json") for k in objs)
        # sha256 matches the stored blob (not just key presence)
        dump_key = [k for k in objs if k.endswith("dump.enc")][0]  # noqa: RUF015
        assert manifest["sha256"] == hashlib.sha256(store.download(dump_key)).hexdigest()
        if legacy:
            # Reproduce the old uncompressed, single-message archive and manifest.
            blob = encrypt_backup(json.dumps(source_dump).encode())
            store.upload(dump_key, blob)
            manifest_key = dump_key.replace("dump.enc", "manifest.json")
            old = json.loads(store.download(manifest_key))
            old["sha256"] = hashlib.sha256(blob).hexdigest()
            store.upload(manifest_key, json.dumps(old).encode())
            store.delete(dump_key.replace("dump.enc", "ledger.json"))
        else:
            blob = store.download(dump_key)
            assert blob.startswith(b"TB2")
            assert len(blob) > hb._STREAM_HEADER_LEN + 2 * (64 + 16)
            payload = json.loads(decrypt_backup(blob))
            assert payload["nodes"] == source_dump["nodes"]
            assert payload["edges"] == source_dump["edges"]
            assert {edge["type"] for edge in payload["edges"]} == {"IMPL", "ABOUT"}
            assert sum(edge["props"] == {"weight": 0.8} for edge in payload["edges"]) == 4
        # registry stamped
        row = registry.query(
            "MATCH (t:Team {id:'team_x'}) RETURN t.backup_latest_at"
        ).result_set
        assert row and row[0][0]

        # list
        listed = list_backups(store, "team_x")
        assert len(listed) == 1
        assert listed[0]["node_count"] == 6

        # Mutate the live graph AFTER backup — restore must prove the swap
        # replaced content, not just that counts happen to match.
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'mutated'})")
        proj.g.query("MATCH (p:Point {id:'pt-0'}) SET p.content = 'corrupted'")

        # restore → swap
        result = restore_backup(
            proj.db, registry, store, dump_key,
            org_id="team_x", graph_name="tortoise",
        )
        assert result["restored"] == {"nodes": 6, "edges": 5}
        assert result["restored"]["edges"] == manifest["edge_count"]
        # live graph (re-selected — handle may be stale after swap) holds the
        # BACKUP content: full content equality vs the source dump
        live = proj.db.select_graph("tortoise")
        live_dump = dump_graph(live, graph_name="tortoise")
        assert _norm_nodes(live_dump["nodes"]) == _norm_nodes(source_dump["nodes"])
        assert _norm_edges(live_dump["edges"], live_dump["nodes"]) == _norm_edges(
            source_dump["edges"], source_dump["nodes"]
        )
        assert live.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 0
        # staging graph cleaned up on success (no temp leak) — exact set, not
        # naming-coupled substring
        assert set(proj.db.list_graphs()) == {"tortoise", "registry_tortoise"}
        # registry restore stamp
        row = registry.query(
            "MATCH (t:Team {id:'team_x'}) RETURN t.backup_restored_at"
        ).result_set
        assert row and row[0][0]
        proj.close()


def test_dump_restore_unlabeled_node():
    """FalkorDB allows unlabeled nodes — restore must preserve them."""
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        proj.g.query("CREATE (n {id:'bare'})")
        dump = dump_graph(proj.g, graph_name="tortoise")
        assert dump["node_count"] == 1
        assert dump["nodes"][0]["labels"] == []
        proj.close()

        proj2 = _make_proj(tmp, "t2.db")
        counts = restore_graph(proj2.g, dump)
        assert counts == {"nodes": 1, "edges": 0}
        row = proj2.g.query("MATCH (n) WHERE NOT n:Meta RETURN labels(n), n.id").result_set
        assert row[0][1] == "bare"
        proj2.close()


def test_dump_restore_embedding_prop():
    """Embedding props survive dump/restore (restore re-encodes vecf32 like the
    SDK write path — sdk.py SET n.embedding = vecf32($embedding))."""
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        proj.g.query("CREATE (p:Point {id:'p1'})")
        proj.g.query(
            "MATCH (p:Point {id:$i}) SET p.embedding = vecf32($v)",
            params={"i": "p1", "v": [0.1, 0.2, 0.3]},
        )
        dump = dump_graph(proj.g, graph_name="tortoise")
        proj.close()

        proj2 = _make_proj(tmp, "t2.db")
        restore_graph(proj2.g, dump)  # must not raise
        emb = proj2.g.query(
            "MATCH (p {id:'p1'}) RETURN p.embedding"
        ).result_set[0][0]
        assert list(emb) == pytest.approx([0.1, 0.2, 0.3])  # float32 rounding
        proj2.close()


def test_empty_graph_full_pipeline(monkeypatch):
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_e', tier:'pro'})")
        store = MemoryStorage()
        manifest = create_backup(proj, registry, store, org_id="team_e", graph_name="tortoise")
        assert manifest["node_count"] == 0
        dump_key = [k for k in store.list("backups/team_e/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        result = restore_backup(
            proj.db, registry, store, dump_key,
            org_id="team_e", graph_name="tortoise",
        )
        assert result["restored"] == {"nodes": 0, "edges": 0}
        live = proj.db.select_graph("tortoise")
        assert live.query("MATCH (n) RETURN count(n)").result_set[0][0] == 0
        assert set(proj.db.list_graphs()) == {"tortoise", "registry_tortoise"}
        proj.close()


def test_restore_empty_backup_over_live_rejected(monkeypatch):
    """Issue #101 class: an empty backup must never replace live data."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_e', tier:'pro'})")
        store = MemoryStorage()
        # empty backup first
        create_backup(proj, registry, store, org_id="team_e", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_e/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        # then seed live data
        _seed(proj.g)
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(RestoreVerificationError, match="empty backup"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_e", graph_name="tortoise",
            )
        # live data untouched
        assert proj.g.query("MATCH (n) WHERE NOT n:Meta RETURN count(n)").result_set[0][0] == 7
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_rejects_layer1_key_prefix_guard(monkeypatch):
    """Isolate layer 1 (key-prefix guard): manifest passes its own check, only
    the key prefix can reject the request."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        # manifest claims team_y (so the MANIFEST guard would PASS for team_y);
        # the key lives under backups/team_x/ — only the key-prefix guard fires
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")
        manifest = json.loads(store.download(manifest_key))
        manifest["org_id"] = "team_y"
        store.upload(manifest_key, json.dumps(manifest).encode())
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="cross-team"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_y", graph_name="tortoise",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_rejects_cross_graph(monkeypatch):
    """Graph isolation within a team: backup of graph A cannot restore into graph B."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="cross-graph"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="other_graph",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        # the target graph was never created
        assert "other_graph" not in set(proj.db.list_graphs())
        proj.close()


def test_restore_rejects_manifest_missing_sha256(monkeypatch):
    """Fail-closed integrity: manifest without sha256 is rejected."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")
        manifest = json.loads(store.download(manifest_key))
        del manifest["sha256"]
        store.upload(manifest_key, json.dumps(manifest).encode())

        with pytest.raises(ValueError, match="missing sha256"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_rejects_cross_team_backup(monkeypatch):
    """P0 tenant isolation layer 1: key-prefix guard."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="cross-team"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_y", graph_name="tortoise",
            )
        # live graph untouched (marker proves no wrongful swap — backup and
        # live both have 6 nodes, so a count assert would be ambiguous)
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_rejects_manifest_team_mismatch(monkeypatch):
    """P0 tenant isolation layer 2: manifest org_id guard (key prefix passes,
    manifest claims another team)."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        # rewrite manifest under the same key to claim a DIFFERENT team
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")
        manifest = json.loads(store.download(manifest_key))
        manifest["org_id"] = "team_y"
        store.upload(manifest_key, json.dumps(manifest).encode())
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="cross-team"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_rejects_unreadable_manifest(monkeypatch):
    """A corrupt manifest must NOT silently disable verification."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")
        store.upload(manifest_key, b"{not json")
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="manifest unreadable"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_verify_count_mismatch_swaps_live_graph(monkeypatch):
    """#1625: verification keys off the AUTHENTICATED payload node LIST, not
    the forgeable plaintext manifest node_count. Forge the manifest's
    node_count (the plaintext a naive verifier would trust) → restore must
    still succeed and swap (the guard derives expected from the payload's
    non-skip nodes, which are sha256-authenticated)."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        source_dump = dump_graph(proj.g, graph_name="tortoise")
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")

        # Forge the MANIFEST's node_count to 999 (plaintext, not part of the
        # payload sha256 chain) — a verifier that trusted the manifest would
        # reject this restore; the guard must key off the payload instead.
        manifest = json.loads(store.download(manifest_key))
        manifest["node_count"] = 999
        store.upload(manifest_key, json.dumps(manifest).encode())

        # mark the live graph so a successful swap is provable
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        # restore must SUCCEED (verification derives from the authenticated
        # payload nodes list, not the forgeable manifest node_count) AND must
        # actually SWAP the live graph — a silent no-op restore would leave
        # the pre-restore marker in place.
        restore_backup(
            proj.db, registry, store, dump_key,
            org_id="team_x", graph_name="tortoise",
        )
        # re-select: the projection's graph handle is stale after the swap
        live = proj.db.select_graph("tortoise")
        assert live.query(
            "MATCH (p:Point {id:'pt-x'}) RETURN count(p)"
        ).result_set[0][0] == 0, "pre-restore marker survived — restore did not swap"
        live_dump = dump_graph(live, graph_name="tortoise")
        assert _norm_nodes(live_dump["nodes"]) == _norm_nodes(source_dump["nodes"]), (
            "restored node set differs from the backed-up payload")
        # Edge-endpoint preservation — a count-preserving rewire would otherwise
        # pass the node-set check above (matches the sibling
        # test_create_backup_list_and_restore_swap).
        assert _norm_edges(live_dump["edges"], live_dump["nodes"]) == _norm_edges(
            source_dump["edges"], source_dump["nodes"])
        proj.close()


def test_restore_integrity_failure_keeps_live_graph(monkeypatch):
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015

        # corrupt the stored blob → sha256 mismatch
        corrupt = bytearray(store.download(dump_key))
        corrupt[5] ^= 0x01
        store.upload(dump_key, bytes(corrupt))
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="integrity"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        # live graph untouched (marker proves no wrongful swap)
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_copy_failure_leaves_temp_intact(monkeypatch):
    """Swap failure: live graph deleted, verified temp graph remains recoverable."""
    import tortoise.hosted_backup as hb

    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015

        real_copy = hb._issue_graph_copy

        def _boom_copy(redis_client, src_name, dst_name):
            if dst_name == "tortoise":  # only the temp→live promotion fails
                raise RuntimeError("copy boom")
            return real_copy(redis_client, src_name, dst_name)

        # #3813: the swap's GRAPH.COPY is now issued through the restore's own
        # client (its own read bound), so the failpoint lives at that seam
        # instead of ``falkordb.Graph.copy``.
        monkeypatch.setattr(hb, "_issue_graph_copy", _boom_copy)
        # #15356: the message carries the SAFETY statement (which the route
        # relays to the customer) — it no longer interpolates the underlying
        # foreign exception's text, so the assertion names the contract rather
        # than the leak. `test_dr_endpoints.py` pins the 503 half of the same
        # contract ("names the verified temp graph as intact").
        # `match=` is an `re.search`, so the POSITIVE half alone cannot prove
        # the foreign text was dropped (review round 2 P2) — assert its absence
        # explicitly, or re-interpolating `: {e}` stays green here.
        with pytest.raises(
            RuntimeError, match=r"verified temp graph .* intact"
        ) as excinfo:
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        assert "copy boom" not in str(excinfo.value), excinfo.value
        # live graph is GONE (deleted before copy) and the verified temp graph
        # survives with full content — the documented recovery copy. The
        # pre-restore safety copy of the original live graph also survives.
        graphs = proj.db.list_graphs()
        assert "tortoise" not in graphs
        extras = [g for g in graphs if g != "registry_tortoise"]
        assert len(extras) == 2  # _restore_ (verified) + _pre_restore_ (original)
        for g in extras:
            assert proj.db.select_graph(g).query("MATCH (n) WHERE NOT n:Meta RETURN count(n)").result_set[0][0] == 6
        proj.close()


def test_restore_verify_edge_count_mismatch(monkeypatch):
    """Second verification guard: payload edge_count mismatch → no swap."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")

        payload = json.loads(decrypt_backup(store.download(dump_key)))
        payload["edge_count"] = 99
        new_blob = encrypt_backup(json.dumps(payload).encode())
        store.upload(dump_key, new_blob)
        manifest = json.loads(store.download(manifest_key))
        manifest["sha256"] = hashlib.sha256(new_blob).hexdigest()
        store.upload(manifest_key, json.dumps(manifest).encode())
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")
        pre_graphs = set(proj.db.list_graphs())

        with pytest.raises(RuntimeError, match="verification failed"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        assert set(proj.db.list_graphs()) == pre_graphs
        proj.close()


def test_restore_rejects_non_dump_payload(monkeypatch):
    """Decrypted payload that isn't a logical dump → ValueError, live untouched."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")

        # replace with a validly-encrypted but non-dump payload
        new_blob = encrypt_backup(json.dumps({"format": "nope"}).encode())
        store.upload(dump_key, new_blob)
        manifest = json.loads(store.download(manifest_key))
        manifest["sha256"] = hashlib.sha256(new_blob).hexdigest()
        store.upload(manifest_key, json.dumps(manifest).encode())
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="not a tortoise logical dump"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_missing_object(monkeypatch):
    """Nonexistent dump.enc → clean ValueError, live graph untouched."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="not found"):
            restore_backup(
                proj.db, registry, store, "backups/team_x/nonexistent/dump.enc",
                org_id="team_x", graph_name="tortoise",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_rejects_manifest_missing_org_id(monkeypatch):
    """Fail-closed tenant isolation: manifest WITHOUT org_id is rejected."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")
        manifest = json.loads(store.download(manifest_key))
        del manifest["org_id"]
        store.upload(manifest_key, json.dumps(manifest).encode())
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="cross-team"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_registry_stamp_failure_is_best_effort(monkeypatch):
    """Restore succeeds even when the registry stamp fails (best-effort)."""
    from falkordb import Graph  # noqa: F401

    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        store = MemoryStorage()
        manifest = create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")  # noqa: F841
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015

        class RegistryDown:
            def query(self, *a, **k):
                raise RuntimeError("registry down")

        # marker proves the swap executed despite the registry failure — planted
        # on the live graph BEFORE restore, gone after
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")
        result = restore_backup(
            proj.db, RegistryDown(), store, dump_key,
            org_id="team_x", graph_name="tortoise",
        )
        assert result["restored"] == {"nodes": 6, "edges": 5}
        live = proj.db.select_graph("tortoise")
        assert live.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 0
        assert live.query("MATCH (n) RETURN count(n)").result_set[0][0] == 6
        assert live.query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0] == 5
        proj.close()


def test_create_backup_distinct_ids_within_second(monkeypatch):
    """Two backups in the same second must not collide on object keys."""
    from tortoise import hosted_backup as hb

    _set_env_key(monkeypatch)

    class _TickDatetime(datetime):
        _n = 0

        @classmethod
        def now(cls, tz=None):
            _TickDatetime._n += 1
            return datetime(2026, 8, 7, 12, 0, 0, microsecond=_TickDatetime._n * 1000, tzinfo=timezone.utc)  # noqa: UP017

    monkeypatch.setattr(hb, "datetime", _TickDatetime)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        m1 = create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        m2 = create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        # same second (timestamp portion before the random suffix), distinct ids
        assert m1["backup_id"].split("/")[1].split("_")[0][:15] == \
            m2["backup_id"].split("/")[1].split("_")[0][:15]
        assert m1["backup_id"] != m2["backup_id"]
        dumps = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")]
        assert len(dumps) == 2  # first backup not silently overwritten
        proj.close()


def test_restore_payload_missing_counts_rejected(monkeypatch):
    """Fail-closed verification: payload without node_count/edge_count is rejected."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")

        payload = json.loads(decrypt_backup(store.download(dump_key)))
        # #1625: verification derives expected_nodes from the payload's non-skip
        # nodes list — a payload with no nodes list has nothing to verify
        # against and must be rejected (fail-closed).
        del payload["nodes"]
        new_blob = encrypt_backup(json.dumps(payload).encode())
        store.upload(dump_key, new_blob)
        manifest = json.loads(store.download(manifest_key))
        manifest["sha256"] = hashlib.sha256(new_blob).hexdigest()
        store.upload(manifest_key, json.dumps(manifest).encode())
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="missing nodes list"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        assert set(proj.db.list_graphs()) == {"tortoise", "registry_tortoise"}
        proj.close()


def test_restore_payload_graph_name_guard(monkeypatch):
    """Authenticated graph isolation: forged payload graph_name rejected even
    when the (unauthenticated) manifest passes."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")

        payload = json.loads(decrypt_backup(store.download(dump_key)))
        payload["graph_name"] = "other_graph"
        new_blob = encrypt_backup(json.dumps(payload).encode())
        store.upload(dump_key, new_blob)
        manifest = json.loads(store.download(manifest_key))
        manifest["sha256"] = hashlib.sha256(new_blob).hexdigest()
        store.upload(manifest_key, json.dumps(manifest).encode())
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="cross-graph"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_staging_cleaned_on_validation_failure(monkeypatch):
    """restore_graph raising (dangling edge) must not leave staging garbage."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")

        payload = json.loads(decrypt_backup(store.download(dump_key)))
        payload["edges"].append({"src": 0, "dst": 99999, "type": "IMPL", "props": {}})
        payload["edge_count"] = len(payload["edges"])
        new_blob = encrypt_backup(json.dumps(payload).encode())
        store.upload(dump_key, new_blob)
        manifest = json.loads(store.download(manifest_key))
        manifest["sha256"] = hashlib.sha256(new_blob).hexdigest()
        manifest["edge_count"] = payload["edge_count"]
        store.upload(manifest_key, json.dumps(manifest).encode())
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="Edge restore incomplete"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        # live untouched AND no staging residue
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        assert set(proj.db.list_graphs()) == {"tortoise", "registry_tortoise"}
        proj.close()


def test_create_backup_orphan_rollback_on_manifest_failure(monkeypatch):
    """Failed manifest upload rolls back the already-stored blob (no orphan)."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")

        class FailingManifestStore(MemoryStorage):
            def upload(self, key, data, content_type=None):
                if key.endswith("manifest.json"):
                    raise RuntimeError("R2 transient failure")
                super().upload(key, data, content_type=content_type)

        store = FailingManifestStore()
        with pytest.raises(RuntimeError, match="transient"):
            create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        # no orphaned blob left behind
        assert store.list("backups/team_x/") == []
        proj.close()


def test_prune_skips_foreign_backup_id(monkeypatch):
    """Delete-path trust: a manifest under this team's prefix whose backup_id
    claims another team must NOT trigger deletion of foreign objects."""
    store = MemoryStorage()
    team_a, team_b = "team_a", "team_b"
    _seed_old_backups(store, team_a, [40])
    _seed_old_backups(store, team_b, [40])
    # plant a forged manifest under team_a's prefix claiming team_b's backup_id
    ids_b = [k for k in store.list(f"backups/{team_b}/") if k.endswith("manifest.json")]
    foreign_bid = ids_b[0].split("/")[1] + "/" + ids_b[0].split("/")[2] if "/" in ids_b[0] else ""
    # backup_id = team_b/<ts>
    forged = {
        "backup_id": foreign_bid,
        "org_id": "team_b",
        "graph_name": "tortoise",
        "created_at": (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),  # noqa: UP017
        "node_count": 1, "edge_count": 0, "sha256": "0" * 64, "format": DUMP_FORMAT,
    }
    store.upload(f"backups/{team_a}/forged/manifest.json", json.dumps(forged).encode())
    store.upload(f"backups/{team_a}/forged/dump.enc", b"blob")

    prune_backups(store, team_a)  # must not crash or delete team_b's objects
    assert len([k for k in store.list(f"backups/{team_b}/") if k.endswith("manifest.json")]) == 1
    # forged manifest itself is skipped (not deleted under team_a)
    assert any("forged" in k for k in store.list(f"backups/{team_a}/"))


def test_restore_rejects_non_dict_manifest(monkeypatch):
    """Valid JSON that isn't an object (list/string) → clean ValueError, not 500."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        manifest_key = dump_key.replace("/dump.enc", "/manifest.json")
        store.upload(manifest_key, b'[1,2,3]')
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        with pytest.raises(ValueError, match="manifest unreadable"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        proj.close()


def test_restore_wrong_key_keeps_live_graph(monkeypatch):
    """Key rotation / env mismatch at restore: decrypt fails, live untouched."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        proj.g.query("CREATE (x:Point {id:'pt-x', content:'marker'})")

        wrong_key = os.urandom(32)
        with pytest.raises(ValueError, match="Cannot restore"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise", key=wrong_key,
            )
        assert proj.g.query("MATCH (p:Point {id:'pt-x'}) RETURN count(p)").result_set[0][0] == 1
        assert set(proj.db.list_graphs()) == {"tortoise", "registry_tortoise"}
        proj.close()


def test_the_graph_restore_path_uses_the_SHARED_rotation_definition():
    """#9601 review cycle 11 (P3): the "one definition" claim is now ENFORCED.

    `decrypt_backup_with_rotation`'s docstring promised it was "the ONE definition
    … shared with the graph restore path", and the PR body repeated it — while
    `restore_backup` still inlined the identical two-step chain
    (`decrypt_backup` → on `ValueError` → `_try_decrypt_with_chain`). There was no
    behavioural difference, which is exactly what made it dangerous: the next
    change to the rotation rule would land in the helper and silently NOT reach
    the load-bearing family (production graph archives), and the docstring would
    keep telling reviewers the two paths are one.

    A structural pin, because the two implementations were behaviourally
    identical: pre-fix this reds on `decrypt_backup(` appearing inside
    `restore_backup`, post-fix the only path is the shared helper.
    """
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent / "tortoise" / "hosted_backup.py").read_text()
    assert "def restore_backup(" in source
    body = source.split("def restore_backup(", 1)[1]
    # Only up to the next top-level def — the prune/other helpers below are not
    # this function's body.
    body = body.split("\ndef ", 1)[0]
    assert "decrypt_backup_with_rotation(blob" in body, (
        "restore_backup must decrypt through the shared rotation helper")
    assert "decrypt_backup(blob" not in body, (
        "restore_backup still calls the ACTIVE-key-only primitive — the inlined "
        "copy the shared helper exists to replace")
    assert "_try_decrypt_with_chain(" not in body, (
        "restore_backup still walks the candidate chain itself instead of calling "
        "decrypt_backup_with_rotation")

    # …and the helper's own claim is scoped honestly: both backup families call
    # it, the export/import pair deliberately does not (their key is identified
    # by a fingerprint carried in the artifact header, not a rotating env key).
    from tortoise.hosted_backup import decrypt_backup_with_rotation

    doc = " ".join((decrypt_backup_with_rotation.__doc__ or "").split())
    assert "tortoise.record_backup" in doc
    assert "restore_backup" in doc
    assert "tortoise.export" in doc, (
        "the docstring must name the callers it deliberately does NOT cover, or a "
        "future lane reads 'one definition' as tree-wide")


def test_prune_intra_team_forged_backup_id(monkeypatch):
    """Delete-path trust: a forged manifest claiming a NEWER backup's id under
    an old key must not delete the newer backup's objects."""
    store = MemoryStorage()
    org_id = "team_p"
    ids = _seed_old_backups(store, org_id, [30, 1])  # old + newest
    newest = ids[1]
    # forge: manifest under the OLD key claiming the NEWEST backup's id
    old_key = f"backups/{ids[30]}/manifest.json"
    forged = json.loads(store.download(old_key))
    forged["backup_id"] = newest
    store.upload(old_key, json.dumps(forged).encode())

    prune_backups(store, org_id)
    # the newest backup's objects survive (deletion is key-derived, not
    # manifest-declared)
    assert any(newest in k for k in store.list(f"backups/{org_id}/"))


def test_org_id_validation(monkeypatch):
    """Path-injecting org_ids are rejected before they touch object keys."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        store = MemoryStorage()
        with pytest.raises(ValueError, match="Invalid org_id"):
            create_backup(proj, registry, store, org_id="x/y", graph_name="tortoise")
        with pytest.raises(ValueError, match="Invalid org_id"):
            restore_backup(proj.db, registry, store, "backups/x/y/a/dump.enc",
                           org_id="x/y", graph_name="tortoise")
        with pytest.raises(ValueError, match="Invalid org_id"):
            prune_backups(store, "x/y")
        proj.close()


def test_restore_live_delete_failure_leaves_recovery_copy(monkeypatch):
    """live_g.delete() raising: live graph untouched, verified temp survives."""
    from falkordb import Graph

    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015

        real_delete = Graph.delete

        def _boom_delete(self):
            if self.name == "tortoise":
                raise RuntimeError("delete boom")
            return real_delete(self)

        monkeypatch.setattr(Graph, "delete", _boom_delete)
        with pytest.raises(RuntimeError, match="Restore swap failed"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        # live graph intact (delete failed → copy onto existing key fails) and
        # the verified temp recovery copy + pre-restore snapshot exist
        assert proj.g.query("MATCH (n) WHERE NOT n:Meta RETURN count(n)").result_set[0][0] == 6
        extras = [g for g in proj.db.list_graphs() if g not in ("tortoise", "registry_tortoise")]
        assert len(extras) == 2  # _restore_ + _pre_restore_
        for g in extras:
            assert proj.db.select_graph(g).query("MATCH (n) WHERE NOT n:Meta RETURN count(n)").result_set[0][0] == 6
        proj.close()


def test_restore_into_missing_live_graph(monkeypatch):
    """Disaster recovery: restore into a DROPPED/lost live graph succeeds —
    delete is best-effort, the verified temp seeds the missing graph."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        # simulate the DR incident: the live graph is gone
        proj.g.delete()

        result = restore_backup(
            proj.db, registry, store, dump_key,
            org_id="team_x", graph_name="tortoise",
        )
        assert result["restored"] == {"nodes": 6, "edges": 5}
        live = proj.db.select_graph("tortoise")
        assert live.query("MATCH (n) RETURN count(n)").result_set[0][0] == 6
        assert live.query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0] == 5
        # no staging residue
        assert set(proj.db.list_graphs()) == {"tortoise", "registry_tortoise"}
        proj.close()


def test_r2storage_env_construction(monkeypatch):
    """Production constructor path: R2Storage() derives endpoint + creds from
    env (hosted_api._backup_storage uses exactly this)."""
    monkeypatch.setenv("R2_ACCOUNT_ID", "acct123")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "ak_env")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "sk_env")
    monkeypatch.setenv("R2_BUCKET", "bkt_env")
    fake = _FakeS3()
    _install_fake_boto3(monkeypatch, _FakeBoto3(fake))

    store = R2Storage()  # no kwargs — the hosted API path
    store.upload("k", b"d")
    assert fake.objects["k"] == b"d"
    assert fake.client_kwargs["endpoint_url"] == "https://acct123.r2.cloudflarestorage.com"
    assert fake.client_kwargs["aws_access_key_id"] == "ak_env"
    assert fake.client_kwargs["aws_secret_access_key"] == "sk_env"


def test_prune_leaves_unpaired_orphan(monkeypatch):
    """Documented behavior: a manifest-less dump.enc (crash artifact) is not
    touched by prune — new orphans are prevented by create_backup rollback."""
    store = MemoryStorage()
    org_id = "team_o"
    _seed_old_backups(store, org_id, [40])
    orphan_key = f"backups/{org_id}/orphan/dump.enc"
    store.upload(orphan_key, b"blob")

    prune_backups(store, org_id)  # no crash
    assert any(k == orphan_key for k in store.list(f"backups/{org_id}/"))


def test_registry_stamp_lands_in_canonical_registry(monkeypatch):
    """The API wiring (registry-namespaced SDK) must stamp the canonical
    registry_control_plane graph — not a per-team phantom graph. This is the
    wiring the code-review flagged: team-namespaced sdk._get_registry() resolves
    to {team}_control_plane, which never contains Team nodes."""
    from tortoise.sdk import TortoiseSDK

    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "t.db")
        reg_sdk = TortoiseSDK(db_path=db_path, namespace="registry")
        org_sdk = TortoiseSDK(db_path=db_path, namespace="team_x")
        # seed a Team node in the canonical registry (as provision does)
        reg_sdk._get_registry().query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        _seed(org_sdk._get_proj().g)
        store = MemoryStorage()

        manifest = create_backup(
            org_sdk._get_proj(), reg_sdk._get_registry(), store,
            org_id="team_x", graph_name="team_team_x",
        )
        assert manifest["node_count"] == 6
        # stamp lands in the canonical registry graph
        row = reg_sdk._get_registry().query(
            "MATCH (t:Team {id:'team_x'}) RETURN t.backup_latest_at"
        ).result_set
        assert row and row[0][0]
        org_sdk.close()
        reg_sdk.close()


def test_restore_live_check_fail_closed_when_list_graphs_fails(monkeypatch):
    """Live-count query AND list_graphs both failing → RestoreVerificationError
    (fail closed), temp graph cleaned, live untouched — never a raw 500."""
    from falkordb import Graph

    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_x', tier:'pro'})")
        store = MemoryStorage()
        create_backup(proj, registry, store, org_id="team_x", graph_name="tortoise")
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015

        real_query = Graph.query
        real_list = type(proj.db).list_graphs

        def _boom_live_query(self, cypher, *a, **k):
            if self.name == "tortoise":
                raise ConnectionError("connection died")
            return real_query(self, cypher, *a, **k)

        def _boom_list_graphs(self):
            raise ConnectionError("connection died")

        monkeypatch.setattr(Graph, "query", _boom_live_query)
        monkeypatch.setattr(type(proj.db), "list_graphs", _boom_list_graphs)
        with pytest.raises(RestoreVerificationError, match="fail closed"):
            restore_backup(
                proj.db, registry, store, dump_key,
                org_id="team_x", graph_name="tortoise",
            )
        # restore the real methods, then assert: live untouched, no staging residue
        monkeypatch.setattr(Graph, "query", real_query)
        monkeypatch.setattr(type(proj.db), "list_graphs", real_list)
        assert "tortoise" in set(proj.db.list_graphs())
        assert not any("_restore_" in g or "_pre_restore_" in g for g in proj.db.list_graphs())
        assert proj.g.query("MATCH (n) WHERE NOT n:Meta RETURN count(n)").result_set[0][0] == 6
        proj.close()


def test_restore_rejects_non_dump_key():
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        registry = proj.db.select_graph("registry_tortoise")
        store = MemoryStorage()
        with pytest.raises(ValueError, match="dump.enc"):  # noqa: RUF043
            restore_backup(
                proj.db, registry, store, "backups/team_x/x/manifest.json",
                org_id="team_x", graph_name="tortoise",
            )
        proj.close()


def test_create_backup_default_graph_name(monkeypatch):
    """graph_name=None → manifest records the projection's actual graph name."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        registry.query("CREATE (t:Team {id:'team_t', tier:'pro'})")
        store = MemoryStorage()
        manifest = create_backup(proj, registry, store, org_id="team_t")
        assert manifest["graph_name"] == proj.g.name  # falls back to the real graph name
        proj.close()


def test_create_backup_registry_stamp_failure_is_best_effort(monkeypatch):
    """Registry stamp is best-effort — backup stays durable if it fails."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)

        class RegistryDown:
            def query(self, *a, **k):
                raise RuntimeError("registry down")

        store = MemoryStorage()
        manifest = create_backup(proj, RegistryDown(), store, org_id="team_x", graph_name="tortoise")
        assert manifest["node_count"] == 6
        assert any(k.endswith("dump.enc") for k in store.list("backups/team_x/"))
        proj.close()


# ── R2 storage ───────────────────────────────────────────────────────────────


def test_r2storage_download_missing_key_normalized(monkeypatch):
    """R2Storage.download normalizes botocore NoSuchKey → KeyError so the
    pipeline maps it to a clean ValueError (Backup object not found)."""
    pytest.importorskip("botocore.exceptions")
    store, fake = _r2_with_fake_boto3(monkeypatch)  # noqa: RUF059
    with pytest.raises(KeyError):
        store.download("backups/nope/dump.enc")


def test_r2storage_non_missing_error_not_swallowed(monkeypatch):
    """Only NoSuchKey is normalized — other S3 errors surface rather than as a
    silent empty result.

    #15356 round-3 P2: this asserts the FOREIGN type specifically, not
    `RuntimeError`. `StorageUnavailable` subclasses `RuntimeError`, so the
    looser assertion passed either way. (The CLASSIFICATION itself is pinned
    botocore-free by
    ``test_r2storage_transport_fault_raises_the_foreign_type`` — this test
    skips wherever boto3 is absent, which includes CI.) """
    pytest.importorskip("botocore.exceptions")
    from botocore.exceptions import ClientError

    store, fake = _r2_with_fake_boto3(monkeypatch)

    def _access_denied(self, Bucket, Key):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetObject")

    monkeypatch.setattr(type(fake), "get_object", _access_denied)
    with pytest.raises(StorageUnavailable, match="R2 download failed"):
        store.download("backups/x/dump.enc")


@pytest.mark.parametrize(
    ("method", "args", "message"),
    [
        ("upload", ("backups/team-001/dump.enc", b"x"), "R2 upload failed"),
        ("create_if_not_exists", ("backups/team-001/claim", b"x"),
         "R2 create_if_not_exists"),
        ("download", ("backups/team-001/dump.enc",), "R2 download failed"),
        ("list", ("backups/team-001/",), "R2 list failed"),
        ("head_bucket", (), "R2 head_bucket failed"),
        ("delete", ("backups/team-001/dump.enc",), "R2 delete failed"),
    ],
)
def test_r2storage_transport_fault_raises_the_foreign_type(
        monkeypatch, method, args, message):
    """A transport fault leaves ``R2Storage`` as ``StorageUnavailable``.

    #15356 round-3 P2: the whole split rests on this classification. The
    tenant-facing backups handlers GENERICISE ``StorageUnavailable`` and
    RELAY a plain ``RuntimeError`` (which is the curated population there), so
    reverting a transport site to ``raise RuntimeError`` would put the object
    key and the bucket straight into a response body — and every pin would
    stay green, because a subclass satisfies ``pytest.raises(RuntimeError)``.

    Deliberately botocore-FREE. ``_s3()`` is the only place boto3 enters, so
    stubbing it drives the REAL method body (including its own
    ``except Exception`` wrap) with no boto3 installed — which matters because
    CI installs ``.[test]``, where boto3 is absent and the boto3-based sibling
    above SKIPS. A pin that never runs is not a pin.

    #15356 review round 11 P2: parametrised over ALL SIX transport methods.
    The hoist is ONE structural fix applied at six sites; pinning only
    ``upload`` left the other five free to revert in EITHER direction with a
    green suite — the remedy silently genericised (``_s3()`` back inside the
    ``try``) or, worse, the LEAK reintroduced (``StorageUnavailable`` back to
    ``RuntimeError``, which the relay arm echoes with the bucket and key).
    ``download``'s boto3-based sibling does not cover it here: it skips in CI.
    One behaviour, one test, at the population's own grain.
    """
    store = R2Storage(endpoint_url="https://r2.invalid", access_key_id="ak",
                      secret_access_key="sk", bucket="acme-prod-backups")

    class _BoomingClient:
        """Every call raises a FOREIGN transport fault naming the bucket and
        the object key — exactly the text a relayed body would echo."""

        def get_paginator(self, name):
            raise RuntimeError(
                f"paginator {name} unavailable — s3://acme-prod-backups")

        def __getattr__(self, _name):
            def _boom(**_kwargs):
                raise RuntimeError(
                    "An error occurred (AccessDenied) — "
                    "s3://acme-prod-backups/backups/team-001/dump.enc")
            return _boom

    monkeypatch.setattr(store, "_s3", lambda: _BoomingClient())
    with pytest.raises(StorageUnavailable, match=message):
        getattr(store, method)(*args)

    # #15356 review round 10 P2: the CLIENT is resolved OUTSIDE the guarded
    # region, so ``_s3()``'s OWN curated config error must reach the caller as
    # a plain ``RuntimeError`` — re-wrapping it as ``StorageUnavailable`` would
    # genericise a self-hoster's only remedy (``boto3`` lives in the
    # ``backups`` extra, so setting ``R2_*`` without it lands exactly here).
    # Reverting the hoist reds HERE. The ``isinstance`` line is the load-bearing
    # one: the wrap interpolates ``{e}``, so the phrase alone survives it.
    def _no_boto3():
        raise RuntimeError(
            "boto3 not installed — install with: pip install 'tortoise[backups]'")

    monkeypatch.setattr(store, "_s3", _no_boto3)
    with pytest.raises(RuntimeError) as excinfo:
        getattr(store, method)(*args)
    assert not isinstance(excinfo.value, StorageUnavailable), excinfo.value
    assert "boto3 not installed" in str(excinfo.value)


def test_r2storage_requires_config(monkeypatch):
    for var in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(RuntimeError, match="R2 not configured"):
        R2Storage()


def test_r2storage_missing_boto3(monkeypatch):
    monkeypatch.setenv("R2_ACCOUNT_ID", "acct")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "sk")
    monkeypatch.setenv("R2_BUCKET", "bkt")
    store = R2Storage()

    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "boto3":
            raise ImportError("no boto3")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    # #15356 round-8 P2: this must raise OUR CURATED message UNWRAPPED. The
    # old assertion was satisfied either way — `StorageUnavailable` subclasses
    # `RuntimeError`, and its wrapped form ("R2 upload failed for k: boto3 not
    # installed …") still `re.search`es "boto3 not installed". So when `_s3()`
    # was called INSIDE `upload`'s try, a missing optional extra was genericised
    # to "Backup failed (err_…)" on every route and this test stayed green.
    # `^` anchors the message, and the isinstance check names the class: either
    # one reds if `_s3()` is ever moved back inside the wrap.
    with pytest.raises(RuntimeError, match=r"^boto3 not installed") as excinfo:
        store.upload("k", b"data")
    assert not isinstance(excinfo.value, StorageUnavailable), excinfo.value


class _FakeS3:
    """Recording S3 client — exercises R2Storage's real plumbing."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.client_kwargs: dict | None = None
        self.put_calls: list[tuple[str, dict]] = []

    def put_object(self, Bucket, Key, Body, **kw):
        self.objects[Key] = Body
        self.put_calls.append((Key, kw))

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            try:
                from botocore.exceptions import ClientError
                raise ClientError(
                    {"Error": {"Code": "NoSuchKey", "Message": "not found"}},
                    "GetObject",
                )
            except ImportError:
                raise KeyError(Key)  # noqa: B904
        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def head_bucket(self, Bucket):
        self.head_bucket_calls: list[str] = getattr(self, "head_bucket_calls", [])
        self.head_bucket_calls.append(Bucket)

    def get_paginator(self, name):
        assert name == "list_objects_v2"

        class _Paginator:
            def __init__(self, s3):
                self.s3 = s3

            def paginate(self, **kwargs):
                keys = sorted(k for k in self.s3.objects if k.startswith(kwargs["Prefix"]))
                for i in range(0, len(keys), 2):  # 2-object pages — exercises the loop
                    yield {"Contents": [{"Key": k} for k in keys[i:i + 2]]}
                yield {}  # trailing page WITHOUT the Contents key — exercises the
                # real code's `page.get("Contents", [])` branch

        return _Paginator(self)


class _FakeBoto3:
    def __init__(self, fake):
        self._fake = fake

    def client(self, *args, **kwargs):
        self._fake.client_kwargs = kwargs
        return self._fake


class _CapturingConfig:
    """Stand-in for `botocore.config.Config` — records the kwargs `_s3()` passes."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.__dict__.update(kwargs)


def _install_fake_boto3(monkeypatch, fake_boto3):
    """Install a boto3 double TOGETHER with the botocore modules the real one ships.

    ⛔ A boto3 double on its own fakes a shape that cannot exist: every real boto3
    install carries `botocore`, and `R2Storage._s3()` builds its client with an
    explicit `botocore.config.Config(max_pool_connections=...)` so the manifest
    fan-out is coupled to a pool THIS code owns. Stubbing only `boto3` would test
    a construction path production never takes.
    """
    stub_botocore = types.ModuleType("botocore")
    stub_config = types.ModuleType("botocore.config")
    stub_config.Config = _CapturingConfig
    stub_botocore.config = stub_config
    monkeypatch.setitem(sys.modules, "botocore", stub_botocore)
    monkeypatch.setitem(sys.modules, "botocore.config", stub_config)
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)


def _r2_with_fake_boto3(monkeypatch) -> tuple[R2Storage, _FakeS3]:
    fake = _FakeS3()
    _install_fake_boto3(monkeypatch, _FakeBoto3(fake))
    store = R2Storage(
        endpoint_url="https://acct.r2.cloudflarestorage.com",
        access_key_id="ak",
        secret_access_key="sk",
        bucket="tortoise-backups",
    )
    return store, fake


def test_r2storage_happy_path(monkeypatch):
    store, fake = _r2_with_fake_boto3(monkeypatch)
    store.upload("backups/a/b/dump.enc", b"blob", content_type="application/octet-stream")
    store.upload("backups/a/b/manifest.json", b"{}", content_type="application/json")
    store.upload("backups/c/d/manifest.json", b"{}")

    # put plumbing: content_type passthrough + endpoint wiring
    assert fake.objects["backups/a/b/dump.enc"] == b"blob"
    assert fake.client_kwargs["endpoint_url"] == "https://acct.r2.cloudflarestorage.com"
    ct = dict(fake.put_calls)["backups/a/b/manifest.json"]["ContentType"]
    assert ct == "application/json"

    # download roundtrip
    assert store.download("backups/a/b/dump.enc") == b"blob"

    # list filters by prefix (paginator loop exercised with 2-item pages)
    assert store.list("backups/a/") == ["backups/a/b/dump.enc", "backups/a/b/manifest.json"]
    assert store.list("backups/c/") == ["backups/c/d/manifest.json"]
    assert store.list("backups/none/") == []

    # delete removes the object
    store.delete("backups/c/d/manifest.json")
    assert store.list("backups/c/") == []


def test_r2storage_head_bucket_is_a_bucket_scoped_probe(monkeypatch):
    """#8422: ``head_bucket`` is the reachability probe the watcher's two-tier
    filing depends on.

    It must be BUCKET-scoped (``head_bucket(Bucket=…)``) — not the account-level
    ``list_buckets``, which R2's S3 API does not reliably support from an
    object-scoped key — return None on success, and RE-RAISE as a ``RuntimeError``
    on failure so a caller cannot read a failed probe as a verdict.
    """
    store, fake = _r2_with_fake_boto3(monkeypatch)
    assert store.head_bucket() is None
    assert fake.head_bucket_calls == ["tortoise-backups"]

    def _boom(Bucket):
        raise ConnectionError("endpoint unreachable")

    fake.head_bucket = _boom
    with pytest.raises(RuntimeError, match="head_bucket failed"):
        store.head_bucket()


def test_memory_storage_head_bucket_is_trivially_reachable():
    """#8422: the in-memory store is a full ``BackupStorage`` — a test double that
    breaks ``list()`` on it is simulating the LISTING tier, not unreachability."""
    assert MemoryStorage().head_bucket() is None


# ── listing / retention ──────────────────────────────────────────────────────


def _seed_old_backups(store: MemoryStorage, org_id: str, days_ago: list[int]) -> dict[int, str]:
    """Seed backups at day offsets; returns {days_ago: backup_id}.

    IDs are derived from the SAME timestamp as created_at (consistent test
    data), with a -1h margin so the `.days` floor never flips the boundary
    (day-7 → age 7.04d, day-6 → age 6.04d).
    """
    now = datetime.now(timezone.utc)  # noqa: UP017
    ids: dict[int, str] = {}
    for i, d in enumerate(days_ago):  # noqa: B007
        created = now - timedelta(days=d) - timedelta(hours=1)
        backup_id = f"{org_id}/{created.strftime('%Y%m%dT%H%M%SZ')}"
        ids[d] = backup_id
        manifest = {
            "backup_id": backup_id,
            "org_id": org_id,
            "graph_name": "tortoise",
            "created_at": created.isoformat(),
            "node_count": 10,
            "edge_count": 3,
            "sha256": "0" * 64,
            "format": DUMP_FORMAT,
        }
        store.upload(f"backups/{backup_id}/manifest.json",
                     json.dumps(manifest).encode())
        store.upload(f"backups/{backup_id}/dump.enc", b"blob")
    return ids


def test_prune_retention_keeps_daily_and_weekly():
    store = MemoryStorage()
    org_id = "team_y"
    # 15 backups: 7 inside daily window, 8 older (each a distinct ISO week)
    days_ago = [0, 1, 2, 3, 4, 5, 6, 7, 14, 21, 28, 35, 42, 49, 56]
    ids = _seed_old_backups(store, org_id, days_ago)

    deleted = prune_backups(store, org_id, keep_daily=7, keep_weekly=4)
    # Weekly anchors are the NEWEST of each distinct older ISO week:
    # days 7, 14, 21, 28 are kept; days 35, 42, 49, 56 are deleted.
    assert sorted(deleted) == sorted([ids[d] for d in (35, 42, 49, 56)])
    remaining = [k for k in store.list(f"backups/{org_id}/") if k.endswith("manifest.json")]
    assert len(remaining) == 11  # 7 daily + 4 weekly
    for d in (0, 1, 2, 3, 4, 5, 6, 7, 14, 21, 28):
        assert any(ids[d] in k for k in remaining), f"backup at day {d} should be kept"


def test_prune_keeps_newest_backup_of_each_week():
    """Weekly-anchor rule: when an older ISO week has 2 backups, only the
    newest survives."""
    now = datetime.now(timezone.utc)  # noqa: UP017
    monday_anchor = (now.date() - timedelta(days=now.date().weekday() + 21))  # 3 weeks back
    friday = datetime.combine(monday_anchor + timedelta(days=4), datetime.min.time(), tzinfo=timezone.utc)  # noqa: UP017
    sunday = datetime.combine(monday_anchor + timedelta(days=6), datetime.min.time(), tzinfo=timezone.utc)  # noqa: UP017
    assert friday.isocalendar()[:2] == sunday.isocalendar()[:2]  # same ISO week

    store = MemoryStorage()
    org_id = "team_t"
    ids: dict[str, str] = {}
    for label, created in (("old", friday), ("new", sunday)):
        bid = f"{org_id}/{created.strftime('%Y%m%dT%H%M%SZ')}"
        ids[label] = bid
        store.upload(
            f"backups/{bid}/manifest.json",
            json.dumps({
                "backup_id": bid, "org_id": org_id, "graph_name": "tortoise",
                "created_at": created.isoformat(), "node_count": 10, "edge_count": 3,
                "sha256": "0" * 64, "format": DUMP_FORMAT,
            }).encode(),
        )
        store.upload(f"backups/{bid}/dump.enc", b"blob")

    deleted = prune_backups(store, org_id, keep_daily=7, keep_weekly=4)
    assert ids["old"] in deleted
    assert ids["new"] not in deleted


def test_prune_deletes_corrupt_created_at():
    store = MemoryStorage()
    org_id = "team_w"
    _seed_old_backups(store, org_id, [20])  # valid old backup (weekly anchor)
    corrupt_id = f"{org_id}/20260801T000000Z"
    store.upload(
        f"backups/{corrupt_id}/manifest.json",
        json.dumps({
            "backup_id": corrupt_id,
            "org_id": org_id,
            "graph_name": "tortoise",
            "created_at": "not-a-date",
            "node_count": 1, "edge_count": 0, "sha256": "0" * 64, "format": DUMP_FORMAT,
        }).encode(),
    )
    store.upload(f"backups/{corrupt_id}/dump.enc", b"blob")

    deleted = prune_backups(store, org_id)
    assert corrupt_id in deleted
    assert not any(k.startswith(f"backups/{corrupt_id}") for k in store.list(f"backups/{org_id}/"))


def test_prune_keeps_only_own_team():
    """Pruning must never touch another tenant's prefix."""
    store = MemoryStorage()
    team_a, team_b = "team_a", "team_b"
    # team_a: 5 distinct older ISO weeks → 4 anchors kept, 5th deleted
    ids_a = _seed_old_backups(store, team_a, [30, 37, 44, 51, 58])
    # team_b: 1 old backup → kept as its own weekly anchor
    ids_b = _seed_old_backups(store, team_b, [30])

    prune_backups(store, team_a)
    # team_b's old backup untouched (prune is prefix-scoped)
    assert any(ids_b[30] in k for k in store.list(f"backups/{team_b}/"))
    # team_a: the 5th-week backup deleted, the 4 anchors + daily kept
    assert not any(ids_a[58] in k for k in store.list(f"backups/{team_a}/"))
    assert any(ids_a[30] in k for k in store.list(f"backups/{team_a}/"))


def test_prune_zero_windows_deletes_all():
    store = MemoryStorage()
    org_id = "team_u"
    ids = _seed_old_backups(store, org_id, [1, 8])
    deleted = prune_backups(store, org_id, keep_daily=0, keep_weekly=0)
    assert sorted(deleted) == sorted(ids.values())
    assert store.list(f"backups/{org_id}/") == []


def test_prune_fewer_than_window_keeps_all():
    store = MemoryStorage()
    org_id = "team_s"
    ids = _seed_old_backups(store, org_id, [0, 1, 2])  # noqa: F841
    assert prune_backups(store, org_id, keep_daily=7, keep_weekly=4) == []
    assert len([k for k in store.list(f"backups/{org_id}/") if k.endswith("manifest.json")]) == 3


def test_prune_handles_naive_created_at():
    """A parseable-but-naive created_at must not crash the whole team's prune."""
    store = MemoryStorage()
    org_id = "team_n"
    ids = _seed_old_backups(store, org_id, [1])  # valid recent backup (kept)
    naive_id = f"{org_id}/20260701T000000Z"
    store.upload(
        f"backups/{naive_id}/manifest.json",
        json.dumps({
            "backup_id": naive_id, "org_id": org_id, "graph_name": "tortoise",
            "created_at": "2026-07-01T00:00:00",  # naive — no tz
            "node_count": 1, "edge_count": 0, "sha256": "0" * 64, "format": DUMP_FORMAT,
        }).encode(),
    )
    store.upload(f"backups/{naive_id}/dump.enc", b"blob")

    deleted = prune_backups(store, org_id)  # must NOT raise TypeError
    # the valid daily backup is never touched
    assert any(ids[1] in k for k in store.list(f"backups/{org_id}/"))
    # the naive backup (2026-07-01, old) is deterministically kept as the
    # team's only weekly anchor — never dropped, never crashes pruning
    assert deleted == []


def test_prune_weekly_cap_drops_oldest_weeks(monkeypatch):
    """Weekly cap binding: when weeks exceed keep_weekly, the OLDEST weeks are
    dropped entirely (even if they hold multiple backups)."""
    from tortoise import hosted_backup as hb

    _freeze_clock(monkeypatch)  # run-date independent (daily/weekly boundary)
    store = MemoryStorage()
    org_id = "team_r"
    now = hb.datetime.now(timezone.utc)  # SAME clock prune_backups will use  # noqa: UP017
    monday_anchor = now.date() - timedelta(days=now.date().weekday() + 21)
    weeks = [
        ("w1a", monday_anchor + timedelta(days=4)),  # Fri (older W1 copy)
        ("w1b", monday_anchor + timedelta(days=6)),  # Sun (newer W1 copy)
        ("w2", monday_anchor + timedelta(days=11)),
        ("w3", monday_anchor + timedelta(days=18)),
    ]
    ids: dict[str, str] = {}
    for label, created in weeks:
        bid = f"{org_id}/{created.strftime('%Y%m%dT%H%M%SZ')}"
        ids[label] = bid
        store.upload(
            f"backups/{bid}/manifest.json",
            json.dumps({
                "backup_id": bid, "org_id": org_id, "graph_name": "tortoise",
                "created_at": datetime.combine(created, datetime.min.time(), tzinfo=timezone.utc).isoformat(),  # noqa: UP017
                "node_count": 10, "edge_count": 3, "sha256": "0" * 64, "format": DUMP_FORMAT,
            }).encode(),
        )
        store.upload(f"backups/{bid}/dump.enc", b"blob")

    deleted = prune_backups(store, org_id, keep_daily=7, keep_weekly=2)
    # W2 + W3 are the 2 newest weeks → kept; the entire oldest week (W1, both
    # copies) is beyond the cap → deleted
    assert sorted(deleted) == sorted([ids["w1a"], ids["w1b"]])
    assert ids["w2"] not in deleted
    assert ids["w3"] not in deleted
    # the same-week newest rule is pinned separately in
    # test_prune_keeps_newest_backup_of_each_week (no cap pressure)


def test_registry_team_node_absent(monkeypatch):
    """No Team node in registry: backup/restore still work; stamps no-op."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")  # EMPTY — no Team node
        store = MemoryStorage()
        manifest = create_backup(proj, registry, store, org_id="team_ghost", graph_name="tortoise")
        assert manifest["node_count"] == 6
        dump_key = [k for k in store.list("backups/team_ghost/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        result = restore_backup(
            proj.db, registry, store, dump_key,
            org_id="team_ghost", graph_name="tortoise",
        )
        assert result["restored"] == {"nodes": 6, "edges": 5}
        # no stamp written (MATCH finds nothing, SET no-ops silently)
        assert registry.query("MATCH (t:Team {id:'team_ghost'}) RETURN count(t)").result_set[0][0] == 0
        proj.close()


def test_prune_and_list_empty_store():
    store = MemoryStorage()
    assert prune_backups(store, "team_q", keep_daily=7, keep_weekly=4) == []
    assert list_backups(store, "team_q") == []


def test_list_backups_skips_corrupt_manifest():
    store = MemoryStorage()
    org_id = "team_v"
    _seed_old_backups(store, org_id, [1])
    bad_id = f"{org_id}/20260701T000000Z"
    store.upload(f"backups/{bad_id}/manifest.json", b"{this is not json")
    store.upload(f"backups/{bad_id}/dump.enc", b"blob")

    listed = list_backups(store, org_id)
    assert len(listed) == 1  # corrupt manifest skipped, no exception
    assert listed[0]["node_count"] == 10


def test_list_backups_sorted_newest_first():
    store = MemoryStorage()
    org_id = "team_z"
    _seed_old_backups(store, org_id, [30, 1])
    listed = list_backups(store, org_id)
    assert len(listed) == 2
    assert listed[0]["created_at"] > listed[1]["created_at"]


# ── #13097: the listing is O(backups) round trips, so the GETs must overlap ────
# The bug these pin: `list_backups` downloaded every manifest SERIALLY, which put
# `GET /v1/backups` over the 60 s edge deadline for a real org (≈420 manifests
# under the default retention) and answered 504 — indistinguishable from a
# storage outage and, worse, from "no backups exist". Each test below pins one
# half of the contract: they overlap (so the deadline is not met), the pool is
# bounded (so a big org does not burst R2), and a real failure still raises
# (so a partial list can never read as a smaller restore set).


class _SlowCountingStorage(MemoryStorage):
    """`MemoryStorage` whose downloads are slow enough to overlap.

    Records the HIGH-WATER MARK of concurrent `download` calls — the property
    under test — plus an optional single key to fail on.
    """

    def __init__(self, *, delay: float = 0.05, fail_on: str | None = None) -> None:
        super().__init__()
        self.delay = delay
        self.fail_on = fail_on
        self._lock = threading.Lock()
        self._inflight = 0
        self.max_inflight = 0
        self.downloads: list[str] = []

    def download(self, key: str) -> bytes:
        with self._lock:
            self._inflight += 1
            self.max_inflight = max(self.max_inflight, self._inflight)
            self.downloads.append(key)
        try:
            time.sleep(self.delay)
            if self.fail_on is not None and self.fail_on in key:
                raise PermissionError("AccessDenied")
            return super().download(key)
        finally:
            with self._lock:
                self._inflight -= 1


def _seed_manifests(store: MemoryStorage, org_id: str, count: int) -> list[str]:
    """Seed `count` per-graph manifests with distinct, increasing timestamps."""
    base = datetime.now(timezone.utc)  # noqa: UP017
    ids: list[str] = []
    for i in range(count):
        created = base - timedelta(minutes=i)
        backup_id = f"{org_id}/g_test/{created.strftime('%Y%m%dT%H%M%SZ')}-{i:03d}"
        store.upload(f"backups/{backup_id}/manifest.json", json.dumps({
            "backup_id": backup_id,
            "org_id": org_id,
            "graph_name": "g_test",
            "created_at": created.isoformat(),
            "node_count": i,
            "edge_count": 0,
            "sha256": "0" * 64,
            "format": DUMP_FORMAT,
        }).encode())
        ids.append(backup_id)
    return ids


def test_list_backups_fetches_manifests_concurrently():
    """#13097: the per-manifest GETs overlap instead of costing one trip each.

    ⛔ The overlap assertion IS the falsifier: on a serial implementation the
    high-water mark is exactly 1. No wall-clock bound is asserted — an earlier
    version of this test compared elapsed time against the serial cost and was
    measured at 0.41 s against a 0.20 s bound on a loaded 10-core box (load avg
    166), i.e. it reddened `main` whenever a lane saturated the host while proving
    nothing `max_inflight` does not already prove.
    """
    store = _SlowCountingStorage(delay=0.01)
    org_id = "team_conc"
    _seed_manifests(store, org_id, 8)

    listed = list_backups(store, org_id)

    assert len(listed) == 8  # completeness is unchanged by the pool
    assert store.max_inflight > 1  # ... and the GETs actually overlapped


def test_list_backups_bounds_manifest_concurrency():
    """#13097: the pool is BOUNDED — a big org must not open one GET per backup."""
    store = _SlowCountingStorage(delay=0.005)
    org_id = "team_big"
    _seed_manifests(store, org_id, 40)

    listed = list_backups(store, org_id)

    assert len(listed) == 40
    assert 1 < store.max_inflight <= _LIST_MANIFEST_MAX_INFLIGHT


def test_the_manifest_concurrency_bound_stays_under_the_client_pool(monkeypatch):
    """#13097: the bound is COUPLED to the pool the client is ACTUALLY BUILT WITH.

    ⛔ This test reads the ceiling from the built client, not from a hand-written
    copy of a library default. The earlier version compared
    `_LIST_MANIFEST_MAX_INFLIGHT` to a module-level literal that mirrored
    botocore's default — two constants in the same file, so it stayed green if
    botocore changed its default OR if `_s3()` grew a `Config(...)` that lowered
    the pool. That is a coupling test that cannot detect the failure it documents.

    Here the client construction is exercised against stubs, so the assertion is
    about the config THIS code passes: a `_s3()` that stops passing one, or that
    passes a smaller pool than the manifest fan-out, fails here. No botocore in
    the test environment is required (it is an optional extra) — which is also
    why the check is not `importorskip`-ed into a permanent skip.
    """
    captured: dict[str, object] = {}

    class _StubBoto3:
        def client(self, *args, **kwargs):
            captured.update(kwargs)
            return object()

    _install_fake_boto3(monkeypatch, _StubBoto3())

    store = R2Storage(
        endpoint_url="https://acct.r2.cloudflarestorage.com",
        access_key_id="ak", secret_access_key="sk", bucket="tortoise-backups",
    )
    store._s3()

    config = captured.get("config")
    assert config is not None, "_s3() built the client WITHOUT a config — the pool is not ours to reason about"
    pool = getattr(config, "max_pool_connections", None)
    assert pool == _STORAGE_MAX_POOL_CONNECTIONS
    assert pool >= _LIST_MANIFEST_MAX_INFLIGHT, (
        "the manifest fan-out exceeds the client's connection pool: every wave "
        "would drop its overflow connections and re-pay TCP+TLS")
    # #13097: the pool must cover TWO listings, not one. `_backup_storage()` caches
    # ONE `R2Storage` (one client), so the budget every concurrent `/v1/backups`
    # request draws on is shared; the constant's own comment buys 32 so that two
    # listings plus the sweep's writes fit. Without this assertion the guard is
    # inert in exactly the direction it documents: raising the fan-out to 16 still
    # satisfies `pool >= fanout` (32 >= 16) while two listings alone occupy the
    # whole pool and every sweep upload drops its connection and re-pays TCP+TLS —
    # the failure this constant exists to prevent. Measured: with the assertion
    # removed, `_LIST_MANIFEST_MAX_INFLIGHT = 16` survives every test in this file.
    assert pool > 2 * _LIST_MANIFEST_MAX_INFLIGHT, (
        "the pool must cover TWO concurrent listings with headroom left for the "
        "sweep's writes — they share this one cached client")


def test_list_backups_surfaces_the_first_failure_in_INPUT_order():
    """#13097: `pool.map`, not `as_completed` — the surfaced error is ORDER-fixed.

    The comment above the pool calls this load-bearing: `map` yields in input
    order, so which exception reaches the caller is identical to the serial loop
    this replaced. `as_completed` would make it depend on network timing, i.e. the
    error an operator sees would change between identical calls.

    The two failing keys are deliberately ANTI-correlated with completion: the
    EARLY one (input index 1) raises `RuntimeError` after 200 ms, the LATE one
    (index 3) raises `PermissionError` after 1 ms. So `map` surfaces the earlier
    key's `RuntimeError`; a `submit` + `as_completed` rewrite surfaces
    `PermissionError` and reddens here. The assertion checks BOTH halves — the
    type AND that the message names the earlier key — because either alone leaves
    a hole: type-only passes a rewrite that still reports the wrong key, and
    key-only passes one that reports the right key as the wrong class.

    ⚠️ Green on the pre-fix serial code too — like the two paired guards above,
    this pins a property the rewrite must PRESERVE, not the speed-up itself.
    `RuntimeError` is chosen so it is outside the skip class; `ValueError`/
    `KeyError`/the decode errors would be swallowed instead of surfacing.
    """
    store = _PerKeyFailureStorage()
    org_id = "team_ordering"
    _seed_manifests(store, org_id, 5)
    keys = [k for k in store.list(f"backups/{org_id}/")
            if k.endswith("/manifest.json")]
    assert len(keys) == 5
    store.plan = {
        keys[1]: (0.20, RuntimeError(f"the earlier key wins: {keys[1]}")),
        keys[3]: (0.001, PermissionError("AccessDenied")),
    }

    with pytest.raises(RuntimeError) as ei:
        list_backups(store, org_id)

    assert keys[1] in str(ei.value), (
        f"expected the input-order failure naming {keys[1]!r}, got {ei.value}")
    assert keys[3] not in str(ei.value), (
        "an as-completed read surfaced the FASTEST failure instead")


def test_list_backups_propagates_a_storage_failure_rather_than_a_partial_list():
    """#13097: concurrency must not turn an outage into a SHORTER list.

    A partial answer reads as "this org has fewer restore points" (or none) on
    the one read a restore depends on, so the failure must escape the pool.
    """
    store = _SlowCountingStorage(delay=0.005)
    org_id = "team_outage"
    ids = _seed_manifests(store, org_id, 5)
    store.fail_on = ids[2]

    with pytest.raises(PermissionError):
        list_backups(store, org_id)


def test_list_backups_still_skips_an_unreadable_manifest_inside_the_pool():
    """#13097: the SKIPPED class (corrupt / pruned) stays skipped under concurrency."""
    store = _SlowCountingStorage(delay=0.005)
    org_id = "team_corrupt"
    _seed_manifests(store, org_id, 6)
    bad_id = f"{org_id}/g_test/19990101T000000Z-bad"
    store.upload(f"backups/{bad_id}/manifest.json", b"{this is not json")

    listed = list_backups(store, org_id)

    assert len(listed) == 6  # the corrupt one is skipped, the rest are complete
    assert bad_id not in {m["backup_id"] for m in listed}


class _PerKeyFailureStorage(MemoryStorage):
    """Fails chosen keys with chosen delays/exception types.

    Exists for the exception-IDENTITY test below: it needs one failing key EARLY
    in input order that fails SLOWLY and a second, LATER key that fails FAST with
    a different type, so "which error surfaces" distinguishes input order from
    completion order.
    """

    def __init__(self) -> None:
        super().__init__()
        self.plan: dict[str, tuple[float, BaseException]] = {}
        self._lock = threading.Lock()
        self.downloads: list[str] = []

    def download(self, key: str) -> bytes:
        with self._lock:
            self.downloads.append(key)
        delay, exc = self.plan.get(key, (0.0, None))
        if exc is not None:
            time.sleep(delay)
            raise exc
        return super().download(key)


def test_list_backups_skips_a_manifest_that_is_not_a_json_object():
    """#13097 review: `None` is the skip sentinel, so a JSON `null` body must be
    skipped explicitly — not silently swallowed by the sentinel while a non-dict
    body like `[1,2]` instead reaches the sort and raises `AttributeError`.

    One rule for every malformed manifest, whichever shape it arrives in.
    """
    store = _SlowCountingStorage(delay=0.005)
    org_id = "team_shapes"
    _seed_manifests(store, org_id, 3)
    for suffix, body in (("null", b"null"), ("list", b"[1,2]"), ("str", b'"hi"')):
        bad = f"{org_id}/g_test/19990101T000000Z-{suffix}"
        store.upload(f"backups/{bad}/manifest.json", body)

    listed = list_backups(store, org_id)

    assert len(listed) == 3  # all three malformed shapes skipped, 3 good ones kept
    assert all(isinstance(m, dict) for m in listed)


def test_r2storage_builds_exactly_one_client_under_concurrent_first_callers(monkeypatch):
    """#13097 review: `R2Storage._s3()`'s lazy init must be ATOMIC.

    The manifest pool makes simultaneous first-callers routine. Without the lock,
    each thread builds its own boto3 client (each with its own urllib3 pool) and
    all but one are dropped unclosed — the connection budget splits and
    construction is re-paid on the first request after a deploy. Deleting the
    lock must fail THIS test.
    """
    constructed: list[object] = []
    record = threading.Lock()

    class _SlowCountingBoto3:
        def client(self, *args, **kwargs):
            time.sleep(0.05)  # widen the window: unserialised, all 8 threads get here
            with record:
                client = object()
                constructed.append(client)
                return client

    _install_fake_boto3(monkeypatch, _SlowCountingBoto3())
    store = R2Storage(
        endpoint_url="https://acct.r2.cloudflarestorage.com",
        access_key_id="ak", secret_access_key="sk", bucket="tortoise-backups",
    )
    got: list[object] = []
    barrier = threading.Barrier(8)

    def _call() -> None:
        barrier.wait(timeout=10)
        got.append(store._s3())

    threads = [threading.Thread(target=_call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(constructed) == 1  # exactly ONE client constructed
    assert len(got) == 8  # every caller got a client ...
    assert len({id(c) for c in got}) == 1  # ... and it was the SAME one
    assert not any(t.is_alive() for t in threads)  # and nobody deadlocked


def test_prune_keep_hourly_day_anchor_semantics(monkeypatch):
    """keep_hourly>0 REPLACES the daily keep-all rule with a bounded retention:

    keep ALL backups younger than keep_hourly hours; one anchor per UTC
    DAY-bucket for ages within the daily horizon; then weekly anchors.

    #2373: the anchor granularity is the UTC DAY (not hour) — hour-bucket
    anchors over-retained ~172 objects/pool over the 7-day horizon vs the
    documented ~35. This test discriminates: two backups in the SAME
    calendar day but DIFFERENT UTC hours, both older than keep_hourly, must
    collapse to the newest (an hour-bucket implementation keeps both).
    """
    _freeze_clock(monkeypatch)
    from datetime import timedelta as _td

    store = MemoryStorage()
    org_id = "team_hourly"
    fixed = datetime(2026, 8, 7, 12, 0, 0, tzinfo=timezone.utc)  # noqa: UP017

    seeds = [
        (1, 0), (23, 0),       # hourly window (< 24h) → kept
        (30, 0), (36, 0),      # SAME calendar day (Aug 6), different hours →
                               # newest (30h) kept, 36h deleted (#2373)
        (55, 0), (55, -10),    # same day (Aug 5) → newest kept, dup deleted
        (100, 0),              # day anchor (< 7d) → kept
        (200, 0),              # weekly zone (8.3d) → weekly anchor kept
        (500, 0), (501, 0),    # weekly zone, same ISO week → newest kept
    ]
    ids: dict[str, str] = {}
    for h, m in seeds:
        created = fixed - _td(hours=h, minutes=m)
        backup_id = f"{org_id}/{created.strftime('%Y%m%dT%H%M%SZ')}"
        ids[f"{h}:{m}"] = backup_id
        manifest = {
            "backup_id": backup_id,
            "org_id": org_id,
            "graph_name": "tortoise",
            "created_at": created.isoformat(),
            "node_count": 10,
            "edge_count": 3,
            "sha256": "0" * 64,
        }
        store.upload(f"backups/{backup_id}/manifest.json", json.dumps(manifest).encode())
        store.upload(f"backups/{backup_id}/dump.enc", b"x")

    deleted = prune_backups(store, org_id, keep_daily=7, keep_weekly=4, keep_hourly=24)

    assert sorted(deleted) == sorted(
        [ids["36:0"], ids["55:0"], ids["501:0"]]
    ), f"deleted={deleted}"
    remaining = [k for k in store.list(f"backups/{org_id}/")
                 if k.endswith("manifest.json")]
    assert len(remaining) == 7
    for h, m in [(1, 0), (23, 0), (30, 0), (55, -10), (100, 0), (200, 0), (500, 0)]:
        assert any(ids[f"{h}:{m}"] in k for k in remaining), f"{h}:{m} should be kept"


def test_prune_keep_hourly_zero_preserves_legacy():
    """keep_hourly=0 (default) is byte-for-byte the legacy keep-all behavior."""
    store = MemoryStorage()
    org_id = "team_legacy"
    days_ago = [0, 1, 2, 3, 4, 5, 6, 7, 14, 21, 28, 35, 42, 49, 56]
    ids = _seed_old_backups(store, org_id, days_ago)

    deleted = prune_backups(store, org_id, keep_daily=7, keep_weekly=4, keep_hourly=0)
    assert sorted(deleted) == sorted([ids[d] for d in (35, 42, 49, 56)])
    remaining = [k for k in store.list(f"backups/{org_id}/") if k.endswith("manifest.json")]
    assert len(remaining) == 11


def test_memory_create_if_not_exists_once():
    """Create-once semantics: True on create, False on collision, content kept."""
    store = MemoryStorage()
    assert store.create_if_not_exists("ops/alerts/STALE-1.json", b"a") is True
    assert store.create_if_not_exists("ops/alerts/STALE-1.json", b"b") is False
    assert store.download("ops/alerts/STALE-1.json") == b"a"  # winner's content wins


def test_r2_create_if_not_exists_412_race(monkeypatch):
    """The 412 race: second creator sees PreconditionFailed → False (adopt)."""

    class _ConditionalS3:
        def __init__(self):
            self.objects: dict[str, bytes] = {}

        def put_object(self, Bucket, Key, Body, **kw):
            if "IfNoneMatch" in kw and Key in self.objects:
                from botocore.exceptions import ClientError

                raise ClientError(
                    {"Error": {"Code": "PreconditionFailed", "Message": "exists"}},
                    "PutObject",
                )
            self.objects[Key] = Body

        def head_object(self, Bucket, Key):
            if Key not in self.objects:
                raise KeyError(Key)
            return {}

    fake = _ConditionalS3()
    _install_fake_boto3(monkeypatch, _FakeBoto3(fake))
    store = R2Storage(
        endpoint_url="https://acct.r2.cloudflarestorage.com",
        access_key_id="ak", secret_access_key="sk", bucket="tortoise-backups",
    )
    assert store.create_if_not_exists("ops/alerts/X.json", b"1") is True
    assert store.create_if_not_exists("ops/alerts/X.json", b"2") is False
    assert fake.objects["ops/alerts/X.json"] == b"1"


def test_r2_create_if_not_exists_fallback_head(monkeypatch):
    """Conditional writes unsupported → HEAD-check fallback (never blind-put)."""

    class _NoConditionalS3:
        def __init__(self):
            self.objects: dict[str, bytes] = {}
            self.put_calls = []

        def put_object(self, Bucket, Key, Body, **kw):
            if "IfNoneMatch" in kw:
                raise RuntimeError("IfNoneMatch not supported by this client")
            self.objects[Key] = Body
            self.put_calls.append(Key)

        def head_object(self, Bucket, Key):
            if Key not in self.objects:
                raise KeyError(Key)
            return {}

    fake = _NoConditionalS3()
    _install_fake_boto3(monkeypatch, _FakeBoto3(fake))
    store = R2Storage(
        endpoint_url="https://acct.r2.cloudflarestorage.com",
        access_key_id="ak", secret_access_key="sk", bucket="tortoise-backups",
    )
    # Existing object via fallback → False, and never overwritten.
    fake.objects["ops/alerts/Y.json"] = b"original"
    assert store.create_if_not_exists("ops/alerts/Y.json", b"new") is False
    assert fake.objects["ops/alerts/Y.json"] == b"original"
    # Ambiguous HEAD (missing object, client without conditionals) → RAISES:
    # a blind-put would weaken the dedup linearization point (review P3).
    with pytest.raises(RuntimeError, match="could not confirm absence"):
        store.create_if_not_exists("ops/alerts/Z.json", b"new")


# ── #669 Supabase-seam stamps (plan Task 5 / P1-3: seam abstraction + fake) ──
# create_backup/restore_backup stamp the control plane through the seam: the
# FalkorDB registry handle (Cypher SET, pre-#669) or the Supabase control
# plane (PostgREST PATCH on the teams row, post-#669). The Supabase side is
# driven through the in-memory FakeControlPlane — zero network.

from tests.fake_control_plane import ErrorControlPlane, FakeControlPlane  # noqa: E402, F401


def test_backup_seam_dialect_detection():
    """The seam discriminates the FalkorDB registry dialect from PostgREST."""
    from tortoise.hosted_backup import _is_supabase_source

    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        registry = proj.db.select_graph("registry_tortoise")
        assert not _is_supabase_source(registry)  # falkordb Graph → Cypher
        assert _is_supabase_source(FakeControlPlane())
        assert _is_supabase_source(FakeControlPlane().seed("organizations", []))

        class _VarArgsStub:  # *args stub → treated as the registry dialect
            def query(self, *a, **k):
                raise RuntimeError("down")

        assert not _is_supabase_source(_VarArgsStub())
        proj.close()


def test_backup_seam_real_supabase_query_signature_pinned():
    """The discriminator keys on the REAL SupabaseControlPlane.query first
    positional param being ``table`` — pin it so a rename can never silently
    break seam detection (all unit tests exercise the fake, which mirrors the
    real signature only by convention)."""
    import inspect

    from tortoise.supabase_control import SupabaseControlPlane

    params = list(inspect.signature(SupabaseControlPlane.query).parameters.values())
    assert params[1].name == "table"


def test_create_backup_stamps_supabase_teams_row(monkeypatch):
    """Supabase mode: create_backup PATCHes backup_latest_at on the RIGHT row."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        cp = FakeControlPlane().seed("organizations", [
            {"id": "team_x", "graph_name": "tortoise", "tier": "pro",
             "backup_enabled": True},
            {"id": "team_y", "graph_name": "tortoise", "tier": "pro",
             "backup_enabled": True},
        ])
        store = MemoryStorage()
        manifest = create_backup(proj, cp, store, org_id="team_x", graph_name="tortoise")
        assert manifest["node_count"] == 6
        row = cp.query("organizations", select=["backup_latest_at"],
                       filters=[("id", "eq", "team_x")])
        assert row[0]["backup_latest_at"]  # stamped on the target team
        other = cp.query("organizations", select=["backup_latest_at"],
                         filters=[("id", "eq", "team_y")])
        assert other[0]["backup_latest_at"] is None  # untouched
        proj.close()


def test_create_backup_supabase_stamp_blip_best_effort(monkeypatch):
    """#669 P3: a Supabase stamp blip must not fail an otherwise-durable backup."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)

        class StampBlip(FakeControlPlane):
            # Seam-interface signature (table first) — dialect detection must
            # recognize it as a Supabase source.
            def query(self, table, *args, **kwargs):
                if kwargs.get("method") == "PATCH":
                    raise RuntimeError("Supabase blip (simulated)")
                return super().query(table, *args, **kwargs)

        store = MemoryStorage()
        manifest = create_backup(
            proj, StampBlip().seed("organizations", [{"id": "team_x"}]), store,
            org_id="team_x", graph_name="tortoise",
        )
        assert manifest["node_count"] == 6
        assert any(k.endswith("dump.enc") for k in store.list("backups/team_x/"))
        assert any(k.endswith("manifest.json") for k in store.list("backups/team_x/"))
        proj.close()


def test_restore_backup_stamps_supabase_teams_row(monkeypatch):
    """Supabase mode: restore_backup PATCHes backup_restored_at on the RIGHT row."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        cp = FakeControlPlane().seed("organizations", [
            {"id": "team_x", "graph_name": "tortoise", "tier": "pro",
             "backup_enabled": True},
        ])
        store = MemoryStorage()
        manifest = create_backup(proj, cp, store, org_id="team_x", graph_name="tortoise")  # noqa: F841
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        result = restore_backup(
            proj.db, cp, store, dump_key, org_id="team_x", graph_name="tortoise",
        )
        assert result["restored"] == {"nodes": 6, "edges": 5}
        row = cp.query("organizations", select=["backup_restored_at"],
                       filters=[("id", "eq", "team_x")])
        assert row[0]["backup_restored_at"]
        proj.close()


def test_restore_supabase_stamp_blip_best_effort(monkeypatch):
    """Restore stays durable when the Supabase restore-stamp PATCH blips."""
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)

        class StampBlip(FakeControlPlane):
            # Seam-interface signature (table first) — dialect detection must
            # recognize it as a Supabase source.
            def query(self, table, *args, **kwargs):
                if kwargs.get("method") == "PATCH":
                    raise RuntimeError("Supabase blip (simulated)")
                return super().query(table, *args, **kwargs)

        store = MemoryStorage()
        manifest = create_backup(  # noqa: F841
            proj, StampBlip().seed("organizations", [{"id": "team_x"}]), store,
            org_id="team_x", graph_name="tortoise",
        )
        dump_key = [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")][0]  # noqa: RUF015
        result = restore_backup(
            proj.db, StampBlip().seed("organizations", [{"id": "team_x"}]), store, dump_key,
            org_id="team_x", graph_name="tortoise",
        )
        assert result["restored"] == {"nodes": 6, "edges": 5}
        live = proj.db.select_graph("tortoise")
        assert live.query("MATCH (n) RETURN count(n)").result_set[0][0] == 6
        proj.close()


# ── #2313 per-graph key layout (Option A) ────────────────────────────────────


def _seed_manifest(store, org_id, graph_id, ts, *, age_days=None):
    """Craft a manifest object (bypassing create_backup) at the given key
    shape so prune tests can control created_at directly.

    ``age_days=None`` → fresh (now); otherwise that many days old.
    """
    now = datetime.now(timezone.utc)  # noqa: UP017
    created = now - timedelta(days=age_days) if age_days is not None else now
    ts_part = f"{ts}_{'0' * 8}"
    backup_id = f"{org_id}/{graph_id}/{ts_part}" if graph_id else f"{org_id}/{ts_part}"
    key = f"backups/{backup_id}"
    manifest = {
        "backup_id": backup_id,
        "org_id": org_id,
        "graph_name": f"graph-{graph_id}" if graph_id else "default-graph",
        "created_at": created.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "node_count": 1, "edge_count": 0,
        "sha256": "x", "format": "tortoise-dump-v1",
    }
    store.upload(f"{key}/dump.enc", b"blob")
    store.upload(f"{key}/manifest.json", json.dumps(manifest).encode())
    return backup_id


def test_create_backup_graph_keyed_layout(monkeypatch):
    _set_env_key(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        store = MemoryStorage()
        manifest = create_backup(
            proj, registry, store, org_id="team_x",
            graph_name="team_x_g_x", graph_id="g_x",
        )
        assert manifest["graph_id"] == "g_x"
        assert manifest["backup_id"].startswith("team_x/g_x/")
        # object keys live under the graph segment
        keys = store.list("backups/team_x/g_x/")
        assert any(k.endswith("dump.enc") for k in keys)
        assert any(k.endswith("manifest.json") for k in keys)
        # team-prefix listing also finds it (team-wide consumers unchanged)
        assert len(list_backups(store, "team_x")) == 1
        proj.close()


def test_list_backups_graph_scoped():
    store = MemoryStorage()
    _seed_manifest(store, "team_x", None, "20200101T000000Z")
    _seed_manifest(store, "team_x", "g_a", "20200101T000000Z")
    _seed_manifest(store, "team_x", "g_b", "20200101T000000Z")
    assert len(list_backups(store, "team_x")) == 3
    got = list_backups(store, "team_x", graph_id="g_a")
    assert len(got) == 1 and got[0]["backup_id"].startswith("team_x/g_a/")
    assert list_backups(store, "team_x", graph_id="default") == []


def test_prune_per_graph_isolation_and_legacy_team_pool():
    store = MemoryStorage()
    # old (prunable) artifacts across legacy + two graphs, plus one fresh
    _seed_manifest(store, "team_x", None, "20200101T000000Z", age_days=30)
    _seed_manifest(store, "team_x", "g_a", "20200101T000000Z", age_days=30)
    _seed_manifest(store, "team_x", "g_b", "20200101T000000Z", age_days=30)
    fresh = _seed_manifest(store, "team_x", "g_a", "20990101T000000Z")

    # per-graph prune only touches g_a's pool (old g_a deleted, fresh kept)
    del_a = prune_backups(store, "team_x", keep_daily=7, keep_weekly=0, graph_id="g_a")
    assert len(del_a) == 1 and del_a[0].startswith("team_x/g_a/")
    assert fresh not in del_a
    # g_b untouched by g_a's prune
    assert len(list_backups(store, "team_x", graph_id="g_b")) == 1
    # team-wide prune deletes the legacy pool but NEVER nested per-graph keys
    del_team = prune_backups(store, "team_x", keep_daily=7, keep_weekly=0)
    assert len(del_team) == 1 and "/g_" not in del_team[0]
    # surviving: g_a fresh (g_a prune kept it), g_b old (never pruned) — the
    # legacy flat artifact is gone; nested keys were not cross-deleted
    assert sorted(list_backups(store, "team_x"), key=lambda m: m["backup_id"])[0]["backup_id"].startswith("team_x/g_a/")
    assert len(list_backups(store, "team_x")) == 2


# ── #2319 bucket-lock immutability + second-region mirror ───────────────────


class _LockedPrefixStorage(MemoryStorage):
    """MemoryStorage that refuses deletes under one prefix — simulates an R2
    bucket-lock retention rule (delete/overwrite blocked inside the window,
    403 AccessDenied / R2 10069 ObjectLockedByBucketPolicy)."""

    def __init__(self, locked_prefix: str) -> None:
        super().__init__()
        self._locked_prefix = locked_prefix
        self.locked_delete_attempts = 0

    def delete(self, key: str) -> None:
        if key.startswith(self._locked_prefix):
            self.locked_delete_attempts += 1
            raise RuntimeError(
                "An error occurred (403) when calling the DeleteObject "
                "operation: AccessDenied — object is protected by a bucket "
                "lock rule (10069 ObjectLockedByBucketPolicy)"
            )
        super().delete(key)


class _CorruptingReadbackStorage(MemoryStorage):
    """Mirror store whose dump read-back returns corrupted bytes (detects
    whether mirror_backup actually verifies the copy)."""

    def download(self, key: str) -> bytes:
        data = super().download(key)
        if key.endswith("dump.enc"):
            return data + b"CORRUPT"
        return data


def test_prune_tolerates_locked_objects_and_keeps_pruning():
    """#2319: a bucket-lock rule blocks deletion inside the window; the prune
    must skip the locked object (retried after the window expires) and STILL
    prune the rest of the pool — a locked object never wedges retention."""
    store = _LockedPrefixStorage(locked_prefix="")
    org_id = "team_z"
    ids = _seed_old_backups(store, org_id, [30, 37, 44, 51, 58, 65])
    # 4 weekly anchors kept (30/37/44/51); 58 and 65 are the candidates.
    store._locked_prefix = f"backups/{ids[65]}/"

    deleted = prune_backups(store, org_id, keep_daily=7, keep_weekly=4)

    # the unlocked candidate was pruned; the locked one was skipped + logged
    assert deleted == [ids[58]]
    assert store.locked_delete_attempts >= 1
    remaining = [k for k in store.list(f"backups/{org_id}/")
                 if k.endswith("manifest.json")]
    assert len(remaining) == 5  # 4 anchors + the still-locked 65
    assert any(ids[65] in k for k in remaining)


def test_prune_zero_windows_tolerates_locked_deletes():
    """Even a zero-window prune (delete EVERYTHING) must not raise when some
    objects are locked — the unlocked ones go, locked ones stay for later."""
    store = _LockedPrefixStorage(locked_prefix="")
    org_id = "team_l"
    ids = _seed_old_backups(store, org_id, [5, 10, 15])
    store._locked_prefix = f"backups/{ids[10]}/"

    deleted = prune_backups(store, org_id, keep_daily=0, keep_weekly=0,
                            keep_hourly=0)

    assert sorted(deleted) == sorted([ids[5], ids[15]])
    remaining = [k for k in store.list(f"backups/{org_id}/")]
    # only the locked pair survives
    assert len(remaining) == 2
    assert all(ids[10] in k for k in remaining)


def test_is_locked_delete_error_classification():
    from tortoise.hosted_backup import _is_locked_delete_error

    assert _is_locked_delete_error(RuntimeError("403 AccessDenied — bucket lock"))
    assert _is_locked_delete_error(RuntimeError("10069 ObjectLockedByBucketPolicy"))
    assert _is_locked_delete_error(RuntimeError("access denied ... protected"))
    assert not _is_locked_delete_error(RuntimeError("connection reset by peer"))
    assert not _is_locked_delete_error(RuntimeError("503 slow down"))


def test_mirror_backup_copies_and_sha256_verifies():
    primary = MemoryStorage()
    mirror = MemoryStorage()
    blob = b"encrypted-dump-blob"
    sha = hashlib.sha256(blob).hexdigest()
    bid = "team_m/20260101T000000Z_abcd"
    primary.upload(f"backups/{bid}/dump.enc", blob)
    primary.upload(f"backups/{bid}/manifest.json", json.dumps({
        "backup_id": bid, "org_id": "team_m", "graph_name": "tortoise",
        "created_at": "2026-01-01T00:00:00+00:00", "node_count": 3,
        "edge_count": 1, "sha256": sha, "format": DUMP_FORMAT,
    }).encode(), content_type="application/json")

    res = mirror_backup(primary, mirror, bid)

    assert res["verified"] is True
    assert res["backup_id"] == bid
    assert mirror.download(f"backups/{bid}/dump.enc") == blob
    assert json.loads(mirror.download(f"backups/{bid}/manifest.json"))["sha256"] == sha


def test_mirror_backup_detects_corrupted_readback():
    """The mirror copy is read-back verified against the manifest sha256 — a
    store that corrupts the copy must fail loudly (never a silent false-OK)."""
    primary = MemoryStorage()
    blob = b"encrypted-dump-blob"
    sha = hashlib.sha256(blob).hexdigest()
    bid = "team_m/20260101T000000Z_abcd"
    primary.upload(f"backups/{bid}/dump.enc", blob)
    primary.upload(f"backups/{bid}/manifest.json", json.dumps({
        "backup_id": bid, "org_id": "team_m", "graph_name": "tortoise",
        "created_at": "2026-01-01T00:00:00+00:00", "node_count": 3,
        "edge_count": 1, "sha256": sha, "format": DUMP_FORMAT,
    }).encode())

    with pytest.raises(RuntimeError, match="sha256 mismatch"):
        mirror_backup(primary, _CorruptingReadbackStorage(), bid)


def test_mirror_backup_requires_manifest_sha256():
    primary = MemoryStorage()
    bid = "team_m/20260101T000000Z_abcd"
    primary.upload(f"backups/{bid}/dump.enc", b"blob")
    primary.upload(f"backups/{bid}/manifest.json",
                   json.dumps({"backup_id": bid}).encode())

    with pytest.raises(RuntimeError, match="sha256 missing"):
        mirror_backup(primary, MemoryStorage(), bid)


def test_effective_lock_seconds_prefix_coverage():
    age3 = {"enabled": True, "prefix": "backups/",
            "condition": {"type": "Age", "maxAgeSeconds": 3 * 86400}}
    # a rule for another prefix does NOT cover backups/
    other = {"enabled": True, "prefix": "logs/",
             "condition": {"type": "Age", "maxAgeSeconds": 90 * 86400}}
    assert effective_lock_seconds([age3]) == 3 * 86400
    assert effective_lock_seconds([other]) is None
    assert effective_lock_seconds([other, age3]) == 3 * 86400
    # the empty prefix rule covers everything
    all_bucket = {"enabled": True, "prefix": "",
                  "condition": {"type": "Age", "maxAgeSeconds": 86400}}
    assert effective_lock_seconds([all_bucket]) == 86400
    # strictest of several covering rules wins
    assert effective_lock_seconds([
        {"enabled": True, "prefix": "backups/",
         "condition": {"type": "Age", "maxAgeSeconds": 86400}},
        age3]) == 3 * 86400


def test_effective_lock_seconds_modes_and_disabled():
    assert effective_lock_seconds([]) is None
    assert effective_lock_seconds(None) is None
    # disabled rules never lock
    disabled = {"enabled": False, "prefix": "backups/",
                "condition": {"type": "Age", "maxAgeSeconds": 999 * 86400}}
    assert effective_lock_seconds([disabled]) is None
    # Indefinite covers → infinite retention
    indefinite = {"enabled": True, "prefix": "backups/",
                  "condition": {"type": "Indefinite"}}
    assert effective_lock_seconds([indefinite]) == float("inf")
    # malformed rules are skipped, not fatal
    assert effective_lock_seconds(
        [{"enabled": True, "prefix": "backups/", "condition": "bogus"}]) is None
    assert effective_lock_seconds(
        [{"enabled": True, "prefix": "backups/",
          "condition": {"type": "Age", "maxAgeSeconds": "NaN"}}]) is None


def test_verify_bucket_lock_statuses():
    rule = {"enabled": True, "prefix": "backups/",
            "condition": {"type": "Age", "maxAgeSeconds": 5 * 86400}}
    # absent — no rule covers the protected prefix
    assert verify_bucket_lock([], expected_days=3)["status"] == "absent"
    assert verify_bucket_lock(
        [{"enabled": True, "prefix": "ops/",
          "condition": {"type": "Age", "maxAgeSeconds": 999 * 86400}}],
        expected_days=3)["status"] == "absent"
    # drift — retention below the contract window (the #2319 alarm state)
    drift = verify_bucket_lock(
        [{"enabled": True, "prefix": "backups/",
          "condition": {"type": "Age", "maxAgeSeconds": 86400}}],
        expected_days=3)
    assert drift["status"] == "drift"
    assert drift["retention_days"] == 1.0
    # verified — meets the expected window
    assert verify_bucket_lock([rule], expected_days=3)["status"] == "verified"
    # infinite retention also verifies
    assert verify_bucket_lock(
        [{"enabled": True, "prefix": "backups/",
          "condition": {"type": "Indefinite"}}],
        expected_days=3)["status"] == "verified"


def test_fetch_lock_rules_parses_payload(monkeypatch):
    from tortoise import hosted_backup as hb

    rules = [{"id": "r1", "enabled": True, "prefix": "backups/",
              "condition": {"type": "Age", "maxAgeSeconds": 259200}}]
    seen = {}

    def fake_get(url, headers, timeout):
        seen["url"] = url
        seen["auth"] = headers["Authorization"]
        return {"success": True, "result": {"rules": rules}}

    monkeypatch.setattr(hb, "_lock_rules_http_get", fake_get)
    got = fetch_r2_bucket_lock_rules("acct-1", "tok", "tortoise-backups")
    assert got == rules
    assert seen["url"] == (
        "https://api.cloudflare.com/client/v4/accounts/acct-1/r2/buckets/"
        "tortoise-backups/lock")
    assert seen["auth"] == "Bearer tok"


def test_fetch_lock_rules_failure_modes(monkeypatch):
    from tortoise import hosted_backup as hb

    # unconfigured (no token) → LockVerificationError
    with pytest.raises(LockVerificationError, match="unconfigured"):
        fetch_r2_bucket_lock_rules("acct", "", "bucket")

    # transport error propagates as LockVerificationError
    def boom(url, headers, timeout):
        raise LockVerificationError("cannot read R2 bucket-lock rules: boom")

    monkeypatch.setattr(hb, "_lock_rules_http_get", boom)
    with pytest.raises(LockVerificationError, match="boom"):
        fetch_r2_bucket_lock_rules("acct", "tok", "bucket")

    # Cloudflare API error body (success: false)
    monkeypatch.setattr(
        hb, "_lock_rules_http_get",
        lambda url, headers, timeout: {"success": False,
                                       "errors": [{"code": 10000}]})
    with pytest.raises(LockVerificationError, match="Cloudflare API error"):
        fetch_r2_bucket_lock_rules("acct", "tok", "bucket")

    # ⛔ THE PAYLOAD IS NOT ECHOED (#15352). Cloudflare's own error text names the route it
    # failed on — `/accounts/<account_id>/r2/buckets/<bucket>/lock` — so raising with it puts
    # both identifiers into the exception string. `security.redact_error` does NOT strip
    # either one (measured: the route survives verbatim), so it is pinned at the SOURCE,
    # which is the only place a guarantee can be made.
    account_id = "9f2c1a4b8e7d6c5b4a3f2e1d0c9b8a7f"
    bucket = "premise-dr-prod"
    monkeypatch.setattr(
        hb, "_lock_rules_http_get",
        lambda url, headers, timeout: {"success": False, "errors": [{
            "code": 7003,
            "message": f"Could not route to /accounts/{account_id}/r2/buckets/{bucket}/lock",
        }]})
    with pytest.raises(LockVerificationError) as excinfo:
        fetch_r2_bucket_lock_rules(account_id, "tok", bucket)
    message = str(excinfo.value)
    assert "7003" in message, (
        f"the error CODE is what a human triages on and must survive: {message!r}"
    )
    assert account_id not in message, (
        f"the CF account id reached the exception text: {message!r}"
    )
    assert bucket not in message, (
        f"the bucket name reached the exception text: {message!r}"
    )

    # ⛔ An OFF-SCHEMA `code` must not become a new echo path. The extraction is
    # deliberately `isinstance(..., int)`-only: a `str(code)` over arbitrary JSON
    # re-echoes the payload if the vendor ever puts the route in `code` rather
    # than `message` — which reproduces the exact leak this raise exists to
    # remove. Measured: without the int guard this assertion fails.
    monkeypatch.setattr(
        hb, "_lock_rules_http_get",
        lambda url, headers, timeout: {"success": False, "errors": [{
            "code": f"Could not route to /accounts/{account_id}/r2/buckets/{bucket}/lock",
            "message": "nested",
        }]})
    with pytest.raises(LockVerificationError) as excinfo:
        fetch_r2_bucket_lock_rules(account_id, "tok", bucket)
    off_schema = str(excinfo.value)
    assert account_id not in off_schema and bucket not in off_schema, (
        f"an off-schema `code` re-echoed the payload: {off_schema!r}"
    )
    assert "no error codes in the response" in off_schema, (
        f"off-schema values must degrade to the stated arm, not vanish silently: {off_schema!r}"
    )

    # unexpected payload shape (result without rules)
    monkeypatch.setattr(
        hb, "_lock_rules_http_get",
        lambda url, headers, timeout: {"success": True, "result": {}})
    with pytest.raises(LockVerificationError, match="payload shape"):
        fetch_r2_bucket_lock_rules("acct", "tok", "bucket")


# ── Pin-and-Quarantine: archive prefix validation / pinned retention ─────────


def test_validate_archive_prefix_rejects_arbitrary_prefixes():
    assert _validate_archive_prefix("backups") == "backups"
    assert _validate_archive_prefix("quarantine") == "quarantine"
    for bad in ("", "other", "../", "backups/", "backups/../", None):
        with pytest.raises(ValueError):
            _validate_archive_prefix(bad)
    store = MemoryStorage()
    with pytest.raises(ValueError):
        prune_backups(store, "team_x", prefix="../")
    with pytest.raises(ValueError):
        list_backups(store, "team_x", prefix="other")
    with pytest.raises(ValueError):
        _delete_backup_objects(store, "team_x/default/20260101T000000Z", prefix="../")


def test_prune_backups_never_deletes_pinned_ids():
    store = MemoryStorage()
    old = _seed_manifest(store, "team_pin", "default", "20200101T000000Z", age_days=30)
    other = _seed_manifest(store, "team_pin", "default", "20200102T000000Z", age_days=30)
    fresh = _seed_manifest(store, "team_pin", "default", "20990101T000000Z")
    deleted = prune_backups(
        store, "team_pin", keep_daily=7, keep_weekly=0, graph_id="default",
        pinned_ids={old},
    )
    assert deleted == [other], deleted
    assert old not in deleted and fresh not in deleted
    surviving = [k for k in store.list("backups/team_pin/default/")
                 if k.endswith("manifest.json")]
    assert any(old in k for k in surviving), surviving
    assert not any(other in k for k in surviving), surviving


def test_quarantine_prefix_listing_and_prune_are_scoped():
    store = MemoryStorage()
    bid = "team_q/default/20200101T000000Z_00000000"
    manifest = {
        "backup_id": bid, "org_id": "team_q", "graph_name": "g",
        "created_at": "2020-01-01T00:00:00", "node_count": 1,
        "edge_count": 0, "sha256": "x", "format": DUMP_FORMAT,
    }
    store.upload(f"quarantine/{bid}/dump.enc", b"blob")
    store.upload(f"quarantine/{bid}/manifest.json",
                 json.dumps(manifest).encode())
    assert list_backups(store, "team_q", graph_id="default") == []
    listed = list_backups(store, "team_q", graph_id="default",
                          prefix="quarantine")
    assert len(listed) == 1 and listed[0]["backup_id"] == bid
    deleted = prune_backups(
        store, "team_q", keep_daily=7, keep_weekly=0, graph_id="default",
        prefix="quarantine",
    )
    assert deleted == [bid]
    assert store.list("quarantine/") == []
    assert store.list("backups/") == []


def test_create_backup_quarantine_prefix_avoids_backups_and_lock(monkeypatch):
    _set_env_key(monkeypatch)
    monkeypatch.setenv("BACKUP_LOCK_ENABLED", "true")
    with tempfile.TemporaryDirectory() as tmp:
        proj = _make_proj(tmp)
        _seed(proj.g)
        registry = proj.db.select_graph("registry_tortoise")
        store = MemoryStorage()
        manifest = create_backup(
            proj, registry, store, org_id="team_x", graph_name="team_x_q",
            graph_id="default", prefix="quarantine",
        )
        assert manifest["backup_id"].startswith("team_x/default/")
        keys = store.list("quarantine/team_x/default/")
        assert any(k.endswith("dump.enc") for k in keys)
        assert any(k.endswith("manifest.json") for k in keys)
        assert any(k.endswith("ledger.json") for k in keys)
        assert store.list("backups/") == []
        assert list_backups(store, "team_x", graph_id="default") == []
        assert len(list_backups(store, "team_x", graph_id="default",
                                prefix="quarantine")) == 1
        rules = [{"prefix": "backups/", "enabled": True,
                  "condition": {"type": "Age", "maxAgeSeconds": 259200}}]
        assert effective_lock_seconds(rules, prefix="backups/") == 259200
        assert effective_lock_seconds(rules, prefix="quarantine/") is None
        proj.close()
