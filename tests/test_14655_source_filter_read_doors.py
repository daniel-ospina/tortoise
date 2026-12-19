"""#14655 — the `#3998` `:Source` payload withholding on the two read doors left open.

The rule (`projection.entities.publishable_payload` / `label_set_publishable` /
`filter_source_props`) says a read must never publish a `:Source`'s undeclared
payload properties (`text`, `content`) — the graph indexes the raw, it is not
the raw store.  `#14593` wired it into four untyped doors; this file pins the two
that could still publish the stored map:

1. **the typed point door** — `tortoise_get(id, type='point')` ->
   `TortoiseSDK._get_point(served_out=...)` used to run
   `MATCH (n:Point {id:$id}) RETURN properties(n)` with no `labels(n)` grading,
   so a hybrid `(:Point:Source)` published `text`/`content` while `_get_entity`
   withheld them.  The error is fixed on the caller-facing arm; the INTERNAL
   accessor (`served_out=None`, used by mid-write paths) stays raw and is
   asserted here so the split is not silently collapsed.
2. **the record-served entity arm** — `get_entity` -> `_get_entity_served`
   returned `ServedAnswer.props` ungraded because `ServedAnswer` carried no
   label set to grade with.  `ServedAnswer` now carries `labels` (internal only:
   `as_wire()` / `absent_wire()` are byte-identical) and the door grades the
   whole set before publishing.

Run with the private lane:

    uv run python tools/test_lane.py run -- tests/test_14655_source_filter_read_doors.py -q
"""
from __future__ import annotations

from tortoise import mcp_server
from tortoise import record_serve as rs

SECRET = "SECRET-SOURCE-BODY-14655"


def _sdk(tmp_path):
    from tortoise.sdk import TortoiseSDK

    return TortoiseSDK(str(tmp_path / "g14655.db"))


def test_typed_point_door_withholds_a_hybrid_points_source_payload(
        tmp_path, monkeypatch):
    """`tortoise_get(id, type='point')` withholds `text`/`content` on a hybrid.

    Both directions are pinned: the hybrid loses the `:Source` half's
    undeclared properties (while its declared identity remains), and a PLAIN
    `:Point` keeps its own `content` (a fix that redacted everything is not a
    fix).  The internal `_get_point(served_out=None)` accessor is asserted to
    stay raw because write paths call it mid-write to build journal snapshots.
    """
    from tortoise.mcp_auth import (
        _current_org_id,
        _current_org_limits,
        _transport_mode,
    )

    monkeypatch.delenv(rs.RECORD_SERVE_ENV, raising=False)
    sdk = _sdk(tmp_path)
    _transport_mode.set("http")
    _current_org_id.set("org_t")
    _current_org_limits.set(None)
    try:
        sdk._get_proj().g._query(
            "CREATE (h:Point:Source {id:'hyb-pt-14655', content:$c, text:$t, "
            "url:'https://example.test/hyb-pt-14655', name:'HYBRID-POINT'}), "
            "(p:Point {id:'plain-pt-14655', content:'a plain point body'})",
            params={"c": SECRET, "t": SECRET}, read_only=False)
        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        hybrid = mcp_server.tortoise_get("hyb-pt-14655", type="point")
        plain = mcp_server.tortoise_get("plain-pt-14655", type="point")
        raw_internal = sdk._get_point("hyb-pt-14655")
    finally:
        sdk.close()
        _transport_mode.set(None)
        _current_org_id.set(None)
        _current_org_limits.set(None)

    assert hybrid.get("id") == "hyb-pt-14655", hybrid
    assert hybrid.get("url") == "https://example.test/hyb-pt-14655", hybrid
    assert "text" not in hybrid, hybrid
    assert "content" not in hybrid, hybrid
    assert SECRET not in repr(hybrid), hybrid
    assert plain.get("content") == "a plain point body", plain
    assert raw_internal.get("text") == SECRET, raw_internal
    assert raw_internal.get("content") == SECRET, raw_internal


def test_typed_point_door_grades_the_record_answers_label_set(
        tmp_path, monkeypatch):
    """The armed point door grades the record label set before publishing.

    `ServedAnswer` carries the record answer's labels internally (never on the
    wire: the attribution sink stays exactly `servedFrom`/`fallbackReason`).
    """
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    sdk = _sdk(tmp_path)
    sdk._record_tenant = ("org_t", "graph_t")
    try:
        def _answer(**_kwargs):
            return rs.ServedAnswer(
                read=rs.READ_POINT_BY_ID,
                coordinate="Point:hyb-pt-armed-14655",
                served_from="record",
                props={"id": "hyb-pt-armed-14655",
                       "url": "https://example.test/armed-14655",
                       "content": SECRET, "text": SECRET},
                matched_label="Point",
                labels=("Point", "Source"))

        monkeypatch.setattr(rs, "serve_point_bounded", _answer)
        served: dict = {}
        out = sdk._get_point("hyb-pt-armed-14655", served_out=served)
    finally:
        sdk.close()

    assert out.get("id") == "hyb-pt-armed-14655", out
    assert out.get("url") == "https://example.test/armed-14655", out
    assert "text" not in out and "content" not in out, out
    assert SECRET not in repr(out), out
    assert served == {"servedFrom": "record", "fallbackReason": None}, served


def test_record_served_entity_door_grades_the_answer_label_set(
        tmp_path, monkeypatch):
    """`get_entity` in an armed mode grades the record answer's label set.

    The hybrid record answer carries `labels=("Object", "Source")` internally;
    the door withholds the undeclared `text`/`objectKind` (the `:Source` half's
    rule, exactly as `_get_entity` does) while keeping identity and the truthful
    attribution.  A plain `:Object` record answer keeps its own `objectKind`.
    """
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    sdk = _sdk(tmp_path)
    sdk._record_tenant = ("org_t", "graph_t")
    try:
        def _hybrid(**_kwargs):
            return rs.ServedAnswer(
                read=rs.READ_ENTITY_UNION_BY_ID,
                coordinate="union:Point|Subject|Object:hyb-obj-14655",
                served_from="record",
                props={"id": "hyb-obj-14655", "name": "HYBRID-OBJ",
                       "url": "https://example.test/hyb-obj-14655",
                       "objectKind": "goal", "text": SECRET},
                matched_label="Object",
                labels=("Object", "Source"))

        monkeypatch.setattr(rs, "serve_entity_bounded", _hybrid)
        hybrid = sdk.get_entity("hyb-obj-14655")

        def _plain(**_kwargs):
            return rs.ServedAnswer(
                read=rs.READ_ENTITY_UNION_BY_ID,
                coordinate="union:Point|Subject|Object:plain-obj-14655",
                served_from="record",
                props={"id": "plain-obj-14655", "name": "PLAIN-OBJ",
                       "objectKind": "goal", "title": ""},
                matched_label="Object",
                labels=("Object",))

        monkeypatch.setattr(rs, "serve_entity_bounded", _plain)
        plain = sdk.get_entity("plain-obj-14655")
    finally:
        sdk.close()

    assert hybrid.get("id") == "hyb-obj-14655", hybrid
    assert hybrid.get("name") == "HYBRID-OBJ", hybrid
    assert hybrid.get("url") == "https://example.test/hyb-obj-14655", hybrid
    assert "text" not in hybrid and "objectKind" not in hybrid, hybrid
    assert SECRET not in repr(hybrid), hybrid
    assert hybrid.get("servedFrom") == "record", hybrid
    assert hybrid.get("fallbackReason") is None, hybrid
    assert "labels" not in hybrid, hybrid
    assert plain.get("objectKind") == "goal", plain
    assert plain.get("servedFrom") == "record", plain


def test_record_served_entity_withholds_a_source_rows_payload(
        tmp_path, monkeypatch):
    """A record-served `:Source` row withholds `text` while keeping declared fields.

    Source is not in today's served union (its parity is still open), so the
    union is widened for this arm; the real `serve_entity` record read,
    `ServedAnswer.labels` and the SDK grading all run end-to-end. The label set
    is what makes the difference — deleting the grading publishes `text`.
    """
    from tests.test_13093_entity_door import TENANT, _opener, _TableConn

    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    monkeypatch.setattr(
        rs, "ENTITY_UNION_LABELS",
        ("Point", "Subject", "Object", "Source"))
    conn = _TableConn({"source": [{
        "id": "src-14655",
        "url": "https://example.test/src-14655",
        "props": {"text": SECRET, "name": "SOURCE-14655"},
    }]})
    monkeypatch.setattr(rs, "open_record", _opener(conn))
    sdk = _sdk(tmp_path)
    sdk._record_tenant = TENANT
    try:
        out = sdk.get_entity("src-14655")
    finally:
        sdk.close()

    assert out.get("id") == "src-14655", out
    assert out.get("url") == "https://example.test/src-14655", out
    assert out.get("servedFrom") == "record", out
    assert out.get("fallbackReason") is None, out
    assert "text" not in out, out
    assert SECRET not in repr(out), out


def test_serve_entity_carries_labels_internally_and_wire_shape_is_unchanged():
    """The record reader populates `labels`, and the wire helpers never emit it."""
    from tests.test_13093_entity_door import TENANT, _opener, _TableConn

    conn = _TableConn(
        {"object": [{"id": "obj-wire-14655", "name": "OBJ", "props": {}}]})
    answer = rs.serve_entity(
        tenant=TENANT, id_val="obj-wire-14655", cache_answer=None,
        connect=_opener(conn), mode=rs.MODE_PREFER)

    assert answer.labels == ("Object",), answer
    assert answer.as_wire() == {"servedFrom": "record", "fallbackReason": None}
    miss = rs.ServedAnswer(
        read=rs.READ_ENTITY_UNION_BY_ID, coordinate="c",
        served_from="record", props=None, labels=("Object", "Source"))
    assert "labels" not in miss.absent_wire()
