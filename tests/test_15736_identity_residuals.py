"""#15736 — Entity identity, structural edge replay and legacy stub resolution."""
from __future__ import annotations

import ast
import os
import re
from operator import methodcaller

import pytest

from tortoise.projection import (
    _replay_write_scope,
    journal_object_surviving_keys,
)
from tortoise.projection.edges import resolve_structural_target, stub_key
from tortoise.sdk import TortoiseSDK

_TORTOISE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tortoise"
)

# The node variable is OPTIONAL (Cypher allows the anonymous `MERGE (:Object {name:$n})`),
# and `{expr}` stands for an interpolation the resolver could not pin to a constant. Both
# shapes were measured misses before #16019 review: the regex required a `\w+` variable and
# an entity label literal, so neither form was ever scanned.
_NON_ID_MERGE_RE = re.compile(
    r"MERGE\s*\(\s*(?:\w+\s*)?:\s*"
    r"(Point|Subject|Object|Event|Source|Session|\{expr\})\s*"
    r"\{(?:[^}]*,)?\s*(?:[\"'\`]?)(name|eventId|url)(?:[\"'\`]?)\s*:",
    re.IGNORECASE,
)
_PCT_FMT_RE = re.compile(
    r"%(?:\(([^)]+)\))?[#0\- +]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[hlL]?[diouxXeEfFgGcrsa%]"
)
_BRACED_FMT_RE = re.compile(r"\{\{|\}\}|\{([^}]*)\}")
#: Work bound on interpolation expansion (a cartesian product over string fragments).
#: It must stay comfortably above the number of constants a scope binds to ONE name — a
#: cap BELOW that silently discards candidates, and when the discarded candidate is the
#: violating property key the guard reports zero violations over a real residual (#16019
#: review, measured: 17 candidates with `"name"` sorting last were dropped at 16). The
#: bound is therefore stated as combinatorial protection, not as a filter: with the whole
#: `tortoise/` tree expanded under it the largest observed expansion is a handful.
_MAX_STR_VARIANTS = 64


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


def test_rename_and_rebuild_invariance(sdk_env):
    """Renaming targets preserves their IDs, structural edges and tag search after replay."""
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

    # Capture a session for replay
    sess = sdk._capture_session(
        [{"role": "user", "content": "Hello uniform id"}],
        session_id="sess_15736_inv",
        harness="cli",
    )
    assert sess["session_id"] == "sess_15736_inv"

    expected_edges = {
        ("aboutSubject", subj_id),
        ("aboutObject", obj_id),
        ("aboutEvent", ev_id),
        ("aboutPoint", p_target),
        ("aboutDocument", doc_id),
        ("extractedFrom", src_id),
    }

    def _succ_edges():
        rows = _ro(
            sdk,
            "MATCH (p:Point {id:$pid})-[r]->(t) "
            "WHERE type(r) IN ['aboutSubject','aboutObject','aboutEvent',"
            "'aboutPoint','aboutDocument','extractedFrom'] "
            "RETURN type(r), t.id",
            pid=p_new,
        )
        return {(r[0], r[1]) for r in rows}

    assert expected_edges <= _succ_edges()

    # Rebuild from the journal and verify the repointed edges survive.
    sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
    assert expected_edges <= _succ_edges()
    assert _ro(sdk, "MATCH (s:Subject {id:$id}) RETURN s.name", id=subj_id) == [["Renamed Subj"]]
    assert _ro(sdk, "MATCH (o:Object {id:$id}) RETURN o.name", id=obj_id) == [["Renamed Obj"]]
    assert _ro(sdk, "MATCH (e:Event {id:$id}) RETURN e.name", id=ev_id) == [["Renamed Event"]]
    assert p_new in {hit["id"] for hit in sdk._query_points_by_tag("roadmap")}
    assert _ro(sdk, "MATCH (s:Session {id:$id}) RETURN s.id", id="sess_15736_inv") == [["sess_15736_inv"]]

    # Verify stub_key emits canonical id for new descriptors and skips empty dicts
    assert stub_key("aboutSubject", {"id": subj_id, "name": "Renamed Subj"}) == ("Subject", subj_id)
    assert stub_key("aboutObject", {"id": obj_id, "name": "Renamed Obj"}) == ("Object", obj_id)
    assert stub_key("aboutEvent", {"id": ev_id, "name": "Renamed Event"}) == ("Event", ev_id)
    assert stub_key("aboutPoint", {"id": p_target}) == ("Point", p_target)
    assert stub_key("aboutSubject", {}) is None
    assert stub_key("aboutSubject", {"id": 42, "name": "Acme"}) == ("Subject", "Acme")


def test_12047_on_match_preserves_survivor_and_legacy_subject_stub(sdk_env):
    """#12047 F-A: id-keyed ON MATCH preserves existing survivor name across both
    graph and read-side carrier models; #8398 legacy Subject stub MERGE keys on `id`."""
    sdk, _, _ = sdk_env
    proj = sdk._get_proj()

    events = [
        {"type": "ObjectRegistered", "id": "obj-12047", "name": "Alpha", "objectKind": "org"},
        {"type": "EntityMutated", "label": "Object", "id": "obj-12047",
         "op": "rename", "state": {"name": "Beta"}},
        {"type": "ObjectRegistered", "id": "obj-12047", "name": "Alpha", "objectKind": "org"},
        {"type": "SubjectAdded", "id": "sub-12047", "name": "Alice", "subjectKind": "person"},
        {"type": "EntityMutated", "label": "Subject", "id": "sub-12047",
         "op": "rename", "state": {"name": "Alicia"}},
        {"type": "SubjectAdded", "id": "sub-12047", "name": "Alice", "subjectKind": "person"},
    ]
    with _replay_write_scope():
        for ev in events:
            proj.apply(ev)

    assert _ro(sdk, "MATCH (o:Object {id:'obj-12047'}) RETURN o.name") == [["Beta"]]
    assert _ro(sdk, "MATCH (s:Subject {id:'sub-12047'}) RETURN s.name") == [["Alicia"]]

    # Read-side surviving-key carrier preserves the renamed name across re-registration
    surviving_ids, surviving_names = journal_object_surviving_keys(events)
    assert "obj-12047" in surviving_ids
    assert "Beta" in surviving_names and "Alpha" not in surviving_names

    # Legacy Subject stub replay uses MERGE (s:Subject {id:$id}): pre-existing
    # node with id='Legacy Stub' and a different name is matched by id (not
    # duplicated by name), while an absent target still mints id==name.
    with _replay_write_scope():
        methodcaller(
            "query",
            "CREATE (s:Subject {id:'Legacy Stub', name:'Some Other Name', subjectKind:'person'})",
        )(proj.g)
    stub = resolve_structural_target(proj.g, "Subject", "Legacy Stub", "aboutSubject", mint=True)
    assert stub is not None and stub["logical"] == "Legacy Stub"
    assert _ro(sdk, "MATCH (s:Subject {id:'Legacy Stub'}) RETURN count(s)") == [[1]]
    assert _ro(sdk, "MATCH (s:Subject {id:'Legacy Stub'}) RETURN s.name, s.subjectKind") == [
        ["Some Other Name", "person"]
    ]

    fresh_stub = resolve_structural_target(
        proj.g, "Subject", "Fresh Legacy Stub", "aboutSubject", mint=True
    )
    assert fresh_stub is not None and fresh_stub["logical"] == "Fresh Legacy Stub"
    assert _ro(sdk, "MATCH (s:Subject {id:'Fresh Legacy Stub'}) RETURN s.name, s.subjectKind") == [
        ["Fresh Legacy Stub", "other"]
    ]


def test_12047_fa_approve_merge_survives_alias_reregistration(sdk_env):
    """#12047 F-A: re-registering a merged-away alias via EventAPI or SDK never
    clobbers the survivor's stored `name` or `canonical_name`."""
    from tortoise.api import EventAPI

    sdk, _, _ = sdk_env
    acme_id = sdk.create_entity("subject", "Acme Holdings", props={"subjectKind": "org"})["node"]["id"]
    team_id = sdk.create_entity("subject", "the team", props={"subjectKind": "org"})["node"]["id"]
    merged = sdk.approve_merge(team_id, action="merge", target_id=acme_id)
    assert merged["survived_id"] == acme_id

    api = EventAPI(sdk._get_event_log(), initiated_by="user", projection=sdk._get_proj())
    alias_sid = api.add_subject("the team")
    assert alias_sid == acme_id
    sdk_alias = sdk.create_entity("subject", "the team")["node"]["id"]
    assert sdk_alias == acme_id

    rows = _ro(sdk, "MATCH (s:Subject {id:$id}) RETURN s.name, s.canonical_name", id=acme_id)
    assert rows == [["Acme Holdings", "acme holdings"]]

    resolved = sdk.create_entity("subject", "Acme Holdings")["node"]["id"]
    assert resolved == acme_id
    assert _ro(sdk, "MATCH (s:Subject) RETURN count(s)") == [[2]]


def test_legacy_eventid_event_and_renamed_subject_resolve_by_identity(sdk_env):
    """#15736 replay resolution: an `aboutEvent` descriptor carrying a legacy
    `eventId` (the only key a pre-#15734 Event holds) must resolve that Event,
    and an `aboutSubject` descriptor carrying a canonical `id` must resolve a
    renamed Subject by that id — without minting a phantom stub beside it."""
    sdk, _, _ = sdk_env
    g = sdk._get_proj().g

    with _replay_write_scope():
        g.query("CREATE (:Event {eventId:'legacy-evt', name:'Legacy Event'})")
    event = resolve_structural_target(g, "Event", "legacy-evt", "aboutEvent")
    assert event is not None
    assert _ro(sdk, "MATCH (e:Event {eventId:'legacy-evt'}) RETURN ID(e)") == [
        [event["internal"]]
    ]

    # `mint=False` is the replay-producer shape (`replay_about_links` passes
    # `mint=bool(link['mint_if_absent'])`), so this row asserts the id-first READ
    # alone: the renamed Subject resolves by its canonical `id` and no stub is
    # minted beside it. (The arm's mint half is pinned separately by
    # `test_12047_on_match_preserves_survivor_and_legacy_subject_stub`, which reds
    # when the arm is removed — measured at #16019 review.)
    with _replay_write_scope():
        g.query("CREATE (:Subject {id:'sub-canon', name:'Renamed Subject'})")
    subject = resolve_structural_target(
        g, "Subject", "sub-canon", "aboutSubject", mint=False
    )
    assert subject is not None and subject["logical"] == "sub-canon"
    assert _ro(sdk, "MATCH (s:Subject) RETURN s.name") == [["Renamed Subject"]]


def _combine_parts(parts_list: list[list[str]]) -> list[str]:
    """Cartesian product of string fragment alternatives, capped to stay linear."""
    acc = [""]
    for choices in parts_list:
        nxt = [prefix + ch for prefix in acc for ch in (choices or ["{expr}"])]
        if not nxt:
            return []
        # Dedupe preserving order and cap combinations
        acc = list(dict.fromkeys(nxt))[:_MAX_STR_VARIANTS]
    return acc


def _format_pct(template: str, rhs: ast.AST, env: dict[str, set[str]]) -> list[str]:
    """Best-effort formatting of `template % rhs` over static AST fragments."""
    pos_vals: list[list[str]] = []
    kw_vals: dict[str, list[str]] = {}
    if isinstance(rhs, ast.Tuple):
        pos_vals = [_eval_template_arg(el, env) for el in rhs.elts]
    elif isinstance(rhs, ast.Dict):
        for k, v in zip(rhs.keys, rhs.values, strict=False):
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                kw_vals[k.value] = _eval_template_arg(v, env)
    else:
        pos_vals = [_eval_template_arg(rhs, env)]

    idx = 0
    parts_list: list[list[str]] = []
    last = 0
    for m in _PCT_FMT_RE.finditer(template):
        if m.start() > last:
            parts_list.append([template[last:m.start()]])
        spec = m.group(0)
        key = m.group(1)
        if spec == "%%":
            parts_list.append(["%"])
        elif key is not None:
            parts_list.append(kw_vals.get(key, ["{expr}"]))
        else:
            choices = pos_vals[idx] if idx < len(pos_vals) else ["{expr}"]
            idx += 1
            parts_list.append(choices)
        last = m.end()
    if last < len(template):
        parts_list.append([template[last:]])
    return _combine_parts(parts_list)


def _format_braced(
    template: str, args: list[ast.AST], keywords: list[ast.keyword], env: dict[str, set[str]],
) -> list[str]:
    """Best-effort formatting of `template.format(*args, **keywords)`."""
    pos_vals = [_eval_template_arg(a, env) for a in args]
    kw_vals = {
        kw.arg: _eval_template_arg(kw.value, env)
        for kw in keywords if kw.arg is not None
    }
    auto_idx = 0
    parts_list: list[list[str]] = []
    last = 0
    for m in _BRACED_FMT_RE.finditer(template):
        if m.start() > last:
            parts_list.append([template[last:m.start()]])
        tok = m.group(0)
        if tok == "{{":
            parts_list.append(["{"])
        elif tok == "}}":
            parts_list.append(["}"])
        else:
            field = (m.group(1) or "").split("!", 1)[0].split(":", 1)[0]
            if field == "":
                choices = pos_vals[auto_idx] if auto_idx < len(pos_vals) else ["{expr}"]
                auto_idx += 1
            elif field.isdigit():
                i = int(field)
                choices = pos_vals[i] if i < len(pos_vals) else ["{expr}"]
            elif field in kw_vals:
                choices = kw_vals[field]
            else:
                choices = ["{expr}"]
            parts_list.append(choices)
        last = m.end()
    if last < len(template):
        parts_list.append([template[last:]])
    return _combine_parts(parts_list)


def _eval_template_arg(node: ast.AST, env: dict[str, set[str]]) -> list[str]:
    vals = _eval_str_expr(node, env)
    return vals if vals else ["{expr}"]


def _eval_str_expr(node: ast.AST, env: dict[str, set[str]]) -> list[str]:
    """Resolve constant, f-string, concatenated (`+`), or formatted (`%`/`.format`) strings."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name) and node.id in env:
        return sorted(env[node.id])[:_MAX_STR_VARIANTS]
    if isinstance(node, ast.JoinedStr):
        parts: list[list[str]] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append([val.value])
            elif isinstance(val, ast.FormattedValue):
                parts.append(_eval_template_arg(val.value, env))
            else:
                parts.append(["{expr}"])
        return _combine_parts(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_str_expr(node.left, env)
        right = _eval_str_expr(node.right, env)
        if left and right:
            return _combine_parts([left, right])
        if left:
            return _combine_parts([left, ["{expr}"]])
        if right:
            return _combine_parts([["{expr}"], right])
        return []
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        templates = _eval_str_expr(node.left, env)
        if not templates:
            return []
        out: list[str] = []
        for tpl in templates:
            out.extend(_format_pct(tpl, node.right, env))
        return list(dict.fromkeys(out))[:_MAX_STR_VARIANTS]
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
    ):
        templates = _eval_str_expr(node.func.value, env)
        if not templates:
            return []
        out = []
        for tpl in templates:
            out.extend(_format_braced(tpl, node.args, node.keywords, env))
        return list(dict.fromkeys(out))[:_MAX_STR_VARIANTS]
    return []


def _record_binding(
    env: dict[str, set[str]], local_assigned: set[str], name: str, vals: list[str],
) -> None:
    """Record resolved string bindings for `name` within the current scope."""
    if name not in local_assigned:
        bucket: set[str] = set()
        env[name] = bucket
        local_assigned.add(name)
    else:
        bucket = env[name]
    for v in vals:
        bucket.add(v)


def _collect_local_bindings(body: list[ast.stmt], parent_env: dict[str, set[str]]) -> dict[str, set[str]]:
    """Build a string-constant map for direct assignments in a scope."""
    env = {k: set(v) for k, v in parent_env.items()}
    local_assigned: set[str] = set()

    def _walk_stmts(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.Assign):
                vals = _eval_str_expr(stmt.value, env)
                if vals:
                    for tgt in stmt.targets:
                        if isinstance(tgt, ast.Name):
                            _record_binding(env, local_assigned, tgt.id, vals)
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
                vals = _eval_str_expr(stmt.value, env)
                if vals:
                    _record_binding(env, local_assigned, stmt.target.id, vals)
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.stmt):
                    _walk_stmts([child])

    # Two passes resolve forward/chained constant assignments within the scope.
    _walk_stmts(body)
    _walk_stmts(body)
    return env


def find_non_id_merges_in_source(src: str, filename: str = "<string>") -> list[str]:
    """Return any non-`id` property-keyed MERGE violations found in `src`."""
    tree = ast.parse(src, filename=filename)
    docstring_ids = {
        id(stmt.value)
        for node in ast.walk(tree)
        if hasattr(node, "body") and isinstance(node.body, list) and node.body
        for stmt in (node.body[0],)
        if isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    }

    seen: set[tuple[int, str]] = set()
    hits: list[str] = []

    def _scan_expr(node: ast.AST, env: dict[str, set[str]]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            sub_env = _collect_local_bindings(node.body, env)
            for child in ast.iter_child_nodes(node):
                _scan_expr(child, sub_env)
            return
        if id(node) in docstring_ids:
            return
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Call)):
            for text in _eval_str_expr(node, env):
                m = _NON_ID_MERGE_RE.search(text)
                if m:
                    key = (getattr(node, "lineno", 0), m.group(0))
                    if key not in seen:
                        seen.add(key)
                        hits.append(f"{getattr(node, 'lineno', '?')}: {m.group(0)!r}")
        for child in ast.iter_child_nodes(node):
            _scan_expr(child, env)

    root_env = _collect_local_bindings(tree.body, {})
    for stmt in tree.body:
        _scan_expr(stmt, root_env)
    return hits


def test_zero_property_keyed_merge_across_tortoise():
    """AST scan over `tortoise/` confirming zero non-`id` property-keyed
    `MERGE` clauses remain for the ID-addressed entity types."""
    violations: list[str] = []

    for root, _dirs, files in os.walk(_TORTOISE_DIR):
        for fn in sorted(files):
            if not fn.endswith(".py"):
                continue
            path = os.path.join(root, fn)
            rel = os.path.relpath(path, _TORTOISE_DIR)
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
            for hit in find_non_id_merges_in_source(src, filename=path):
                violations.append(f"{rel}:{hit}")

    assert not violations, f"non-id MERGE clause(s) remain in tortoise/: {violations}"


def test_non_id_merge_guard_catches_dynamic_patterns():
    """Regression proof for the AST guard itself: variable interpolation, string
    concatenation, `%`/`.format()` templates, and non-first property-map keys."""
    cases = [
        'def f():\n    merge_key = "name"\n    return f"MERGE (s:Subject {{{merge_key}:$key}})"\n',
        'MERGE_PROP = "url"\ndef f():\n    return f"MERGE (s:Source {{{MERGE_PROP}:$u}})"\n',
        'def f():\n    return "MERGE (e:Event {" + "eventId" + ":$eid})"\n',
        'def f():\n    return "MERGE (o:Object {%s:$n})" % "name"\n',
        'def f():\n    return "MERGE (p:Point {{id:$id, {k}:$n}})".format(k="name")\n',
        # Anonymous node — no variable to match on.
        'def f():\n    return "MERGE (:Object {name:$n})"\n',
        # Interpolated LABEL whose binding is not a constant: the label resolves to the
        # `{expr}` placeholder, and a non-`id` key under an unknown label still has to be
        # reported rather than assumed safe.
        'def f(lbl):\n    return f"MERGE (x:{lbl} {{name:$k}})"\n',
        # More constant candidates for ONE name than any expansion bound may drop: the
        # violating key sorts LAST, which is exactly the shape a truncating cap hides.
        'def f():\n'
        + "".join(f'    k = "a{i:02d}"\n' for i in range(16))
        + '    k = "name"\n    return f"MERGE (s:Subject {{{k}:$n}})"\n',
    ]
    for snippet in cases:
        assert find_non_id_merges_in_source(snippet), f"AST guard missed pattern:\n{snippet}"
    clean = 'def f():\n    merge_key = "id"\n    return f"MERGE (s:Subject {{{merge_key}:$key}}) ON MATCH SET s.name=$name"\n'
    assert not find_non_id_merges_in_source(clean)
