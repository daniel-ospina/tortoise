"""#15736 — `:Tag` canonical `id`, Subject/Object/stub_key residuals, and 7-type invariance.

Coarse-grained behavioural pins covering:
1. `:Tag` deterministic `id = tag_<sha256(normalized_name)[:16]>` (case-sensitive
   for `str`, distinct type-tag for `int`), `:Tag(id)` / `:Tag(name)` range
   indexes, and orphan cleanup across live + `rebuild_all`;
2. 7-node-type (`Point`, `Subject`, `Object`, `Event`, `Source` doc + corpus D10,
   `Tag`, `Session`) rename/alias + supersede + `rebuild_all` identity invariance;
3. `#8919` (`ON MATCH` name update + carrier-model parity) and `#8398` legacy
   `how="name"` replay / `_mint_subject_stub` `id`-keyed MERGE;
4. Zero non-`id` property-keyed `MERGE` (`{name:`, `{eventId:`, `{url:`) across
   the 7 core ontology labels in `tortoise/`.
"""
from __future__ import annotations

import ast
import os
import re

import pytest

from tortoise.ids import TAG_ID_PREFIX, deterministic_tag_id, normalize_tag_name
from tortoise.projection import (
    _EXISTENCE_EXISTS,
    _RANGE_INDEX_LABEL_PROPS,
    FalkorProjection,
    _existence_state,
    _replay_write_scope,
    journal_epistemic_existence,
    journal_object_surviving_keys,
)
from tortoise.projection.edges import resolve_structural_target, stub_key
from tortoise.sdk import TortoiseSDK

_TORTOISE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tortoise"
)

_NON_ID_MERGE_RE = re.compile(
    r"MERGE\s*\(\s*\w+\s*:\s*(Point|Subject|Object|Event|Source|Tag|Session)\s*"
    r"\{\s*(name|eventId|url)\s*:",
    re.IGNORECASE,
)


@pytest.fixture()
def sdk_env(tmp_path):
    """Journal-backed TortoiseSDK with isolated embedded FalkorDB."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal_path = events_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "t15736.db"), event_log_path=str(journal_path))
    yield sdk, events_dir, tmp_path
    sdk.close()


def _ro(sdk: TortoiseSDK, cypher: str, **params):
    proj = sdk._get_proj()
    return proj.g.ro_query(cypher, params=params or None).result_set


def test_tag_deterministic_id_roundtrip_and_rebuild(sdk_env):
    """`:Tag` derives deterministic `tag_<16hex>` id, preserves case and `int`
    round-trip, declares range indexes on `(id, name)`, and survives rebuild."""
    sdk, events_dir, _ = sdk_env

    # Index declarations must carry Tag(id) and Tag(name)
    prop_map = dict(_RANGE_INDEX_LABEL_PROPS)
    assert prop_map.get("Tag") == ("id", "name")
    assert ("Tag", "id", "RANGE") in FalkorProjection._REQUIRED_RANGE_INDEXES
    assert ("Tag", "name", "RANGE") in FalkorProjection._REQUIRED_RANGE_INDEXES

    # Normalization preserves case and separates int vs str tags
    assert normalize_tag_name("  Alpha ") == "Alpha"
    assert deterministic_tag_id("Alpha") != deterministic_tag_id("alpha")
    assert deterministic_tag_id(123) != deterministic_tag_id("123")
    assert deterministic_tag_id("Alpha").startswith(TAG_ID_PREFIX)

    p1 = sdk._create_point("statement", "Claim one", tags=["Alpha", "alpha", 123])["id"]
    p2 = sdk._create_point("statement", "Claim two", tags=["Alpha", "123"])["id"]

    rows = _ro(sdk, "MATCH (t:Tag) RETURN t.id, t.name")
    by_name = {r[1]: r[0] for r in rows}
    assert len(rows) == 4, f"expected 4 distinct Tag nodes, got {rows}"
    for tag_val in ("Alpha", "alpha", 123, "123"):
        assert by_name[tag_val] == deterministic_tag_id(tag_val)

    # Read path via `name` still works (backed by Tag(name) range index)
    alpha_hits = sdk._query_points_by_tag("Alpha")
    assert {pt["id"] for pt in alpha_hits} == {p1, p2}

    # Rebuild preserves identical Tag ids and TAGGED edges
    sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
    rebuilt_rows = _ro(sdk, "MATCH (t:Tag) RETURN t.id, t.name")
    assert {r[1]: r[0] for r in rebuilt_rows} == by_name

    # Removing last Point using "alpha" sweeps orphaned Tag node
    sdk._update_point(p1, tags=["Alpha", 123])
    remaining_names = {r[0] for r in _ro(sdk, "MATCH (t:Tag) RETURN t.name")}
    assert "alpha" not in remaining_names
    assert {"Alpha", 123, "123"} <= remaining_names


def test_7_node_type_rename_and_rebuild_invariance(sdk_env):
    """Renaming / aliasing mutable properties across all 7 node types keeps
    every immutable `id` and structural edge invariant across `rebuild_all`."""
    sdk, events_dir, _ = sdk_env
    proj = sdk._get_proj()

    subj_id = sdk._create_subject("Original Subj", "org")["id"]
    obj_id = sdk._create_object("Original Obj", "document")["id"]
    ev_id = sdk._create_event("Original Event", "decision")["id"]
    src_res = sdk.register_source(
        "https://example.test/v1/doc", "document", title="Doc v1",
    )
    src_id = src_res["id"] if isinstance(src_res, dict) else src_res
    # Document Source (:Source {documentKind:...}) for aboutDocument
    doc_id = sdk.create_entity("document", "Spec v1", props={"documentKind": "brief"})["node"]["id"]

    p_target = sdk._create_point("statement", "Target claim", status="live")["id"]
    p_old = sdk._create_point(
        "statement", "Primary claim", status="live",
        tags=["roadmap"],
        extractedFrom="https://example.test/v1/doc",
    )["id"]
    p_new = sdk._create_point(
        "statement", "Successor claim", status="live", tags=["roadmap"],
    )["id"]

    # Attach structural edges across Point/Subject/Object/Event/Source(doc+prov)
    assert proj.create_about_edge(p_old, subj_id, "aboutSubject")
    assert proj.create_about_edge(p_old, obj_id, "aboutObject")
    assert proj.create_about_edge(p_old, ev_id, "aboutEvent")
    assert proj.create_about_edge(p_old, p_target, "aboutPoint")
    assert proj.create_about_edge(p_old, doc_id, "aboutDocument")

    # Supersede p_old -> p_new: DirectEdgeRepoint must emit canonical id keys
    sdk._supersede_point(p_old, p_new)

    # Rename Subject, Object, Event, and Point targets AFTER supersede
    sdk.update_knowledge(subj_id, name="Renamed Subj")
    sdk.update_knowledge(obj_id, name="Renamed Obj")
    sdk.update_knowledge(ev_id, name="Renamed Event")
    sdk.update_knowledge(p_target, content="Renamed Target Claim")

    # Session node (7th core type) captured via private door
    sess = sdk._capture_session(
        [{"role": "user", "content": "Hello uniform id"}],
        session_id="sess_15736_inv",
        harness="cli",
    )
    assert sess["session_id"] == "sess_15736_inv"

    tag_id = deterministic_tag_id("roadmap")
    expected_edges = {
        ("aboutSubject", subj_id),
        ("aboutObject", obj_id),
        ("aboutEvent", ev_id),
        ("aboutPoint", p_target),
        ("aboutDocument", doc_id),
        ("extractedFrom", src_id),
        ("TAGGED", tag_id),
    }

    def _succ_edges():
        rows = _ro(
            sdk,
            "MATCH (p:Point {id:$pid})-[r]->(t) "
            "WHERE type(r) IN ['aboutSubject','aboutObject','aboutEvent',"
            "'aboutPoint','aboutDocument','extractedFrom','TAGGED'] "
            "RETURN type(r), t.id",
            pid=p_new,
        )
        return {(r[0], r[1]) for r in rows}

    assert expected_edges <= _succ_edges()

    # Rebuild from journal and verify all 7 node types & re-pointed edges survive
    sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
    assert expected_edges <= _succ_edges()
    assert _ro(sdk, "MATCH (s:Subject {id:$id}) RETURN s.name", id=subj_id) == [["Renamed Subj"]]
    assert _ro(sdk, "MATCH (o:Object {id:$id}) RETURN o.name", id=obj_id) == [["Renamed Obj"]]
    assert _ro(sdk, "MATCH (e:Event {id:$id}) RETURN e.name", id=ev_id) == [["Renamed Event"]]
    assert _ro(sdk, "MATCH (t:Tag {id:$id}) RETURN t.name", id=tag_id) == [["roadmap"]]
    assert _ro(sdk, "MATCH (s:Session {id:$id}) RETURN s.id", id="sess_15736_inv") == [["sess_15736_inv"]]

    # Verify stub_key emits canonical id for new descriptors and skips empty dicts
    assert stub_key("aboutSubject", {"id": subj_id, "name": "Renamed Subj"}) == ("Subject", subj_id)
    assert stub_key("aboutObject", {"id": obj_id, "name": "Renamed Obj"}) == ("Object", obj_id)
    assert stub_key("aboutEvent", {"id": ev_id, "name": "Renamed Event"}) == ("Event", ev_id)
    assert stub_key("aboutPoint", {"id": p_target}) == ("Point", p_target)


def test_8919_on_match_name_sync_models_and_legacy_subject_stub(sdk_env):
    """#8919: id-keyed ON MATCH updates name across graph and both read-side
    carrier models; #8398 legacy Subject stub MERGE keys on `id`."""
    sdk, _, _ = sdk_env
    proj = sdk._get_proj()

    events = [
        {"type": "ObjectRegistered", "id": "obj-8919", "name": "Alpha", "objectKind": "org"},
        {"type": "EntityMutated", "label": "Object", "id": "obj-8919",
         "op": "rename", "state": {"name": "Beta"}},
        {"type": "ObjectRegistered", "id": "obj-8919", "name": "Alpha", "objectKind": "org"},
        {"type": "SubjectAdded", "id": "sub-8919", "name": "Alice", "subjectKind": "person"},
        {"type": "EntityMutated", "label": "Subject", "id": "sub-8919",
         "op": "rename", "state": {"name": "Alicia"}},
        {"type": "SubjectAdded", "id": "sub-8919", "name": "Alice", "subjectKind": "person"},
    ]
    with _replay_write_scope():
        for ev in events:
            proj.apply(ev)

    assert _ro(sdk, "MATCH (o:Object {id:'obj-8919'}) RETURN o.name") == [["Alpha"]]
    assert _ro(sdk, "MATCH (s:Subject {id:'sub-8919'}) RETURN s.name") == [["Alice"]]

    # Carrier models agree with the graph: id is tracked under the new name
    boundary = journal_epistemic_existence(events)
    assert _existence_state(*boundary[("Object", "obj-8919")], len(events) - 1) == _EXISTENCE_EXISTS
    assert _existence_state(*boundary[("Subject", "sub-8919")], len(events) - 1) == _EXISTENCE_EXISTS
    surviving_ids, surviving_names = journal_object_surviving_keys(events)
    assert "obj-8919" in surviving_ids
    assert "Alpha" in surviving_names and "Beta" not in surviving_names

    # Legacy Subject stub replay uses MERGE (s:Subject {id:$id}) and keeps deterministic id==name
    stub = resolve_structural_target(proj.g, "Subject", "Legacy Stub", "aboutSubject", mint=True)
    assert stub is not None and stub["logical"] == "Legacy Stub"
    assert _ro(sdk, "MATCH (s:Subject {id:'Legacy Stub'}) RETURN s.name, s.subjectKind") == [
        ["Legacy Stub", "other"]
    ]


def test_zero_property_keyed_merge_across_tortoise():
    """AST scan over `tortoise/` confirming zero non-`id` property-keyed
    `MERGE` clauses remain for any of the 7 core ontology node types."""
    violations: list[str] = []

    for root, _dirs, files in os.walk(_TORTOISE_DIR):
        for fn in sorted(files):
            if not fn.endswith(".py"):
                continue
            path = os.path.join(root, fn)
            rel = os.path.relpath(path, _TORTOISE_DIR)
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
            tree = ast.parse(src, filename=path)

            # Skip pure docstring Expr statements
            docstring_ids = {
                id(stmt.value)
                for node in ast.walk(tree)
                if hasattr(node, "body") and isinstance(node.body, list) and node.body
                for stmt in (node.body[0],)
                if isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            }

            for node in ast.walk(tree):
                if id(node) in docstring_ids:
                    continue
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    text = node.value
                elif isinstance(node, ast.JoinedStr):
                    text = "".join(
                        v.value if isinstance(v, ast.Constant) and isinstance(v.value, str)
                        else "{expr}"
                        for v in node.values
                    )
                else:
                    continue
                m = _NON_ID_MERGE_RE.search(text)
                if m:
                    violations.append(f"{rel}:{getattr(node, 'lineno', '?')}: {m.group(0)!r}")

    assert not violations, f"non-id MERGE clause(s) remain in tortoise/: {violations}"
