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

WITHHELD_SOURCE_BODY = "WITHHELD-SOURCE-BODY-14655"
WITHHELD_POINT_HYBRID = "WITHHELD-HYBRID-POINT-BODY-16965"
WITHHELD_POINT_PRIVATE = "WITHHELD-PRIVATE-POINT-BODY-16965"
POINT_TERM = "quokka16965"
DOC_TERM = "pelican16965"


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
            params={"c": WITHHELD_SOURCE_BODY, "t": WITHHELD_SOURCE_BODY},
            read_only=False)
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
    assert WITHHELD_SOURCE_BODY not in repr(hybrid), hybrid
    assert plain.get("content") == "a plain point body", plain
    assert raw_internal.get("text") == WITHHELD_SOURCE_BODY, raw_internal
    assert raw_internal.get("content") == WITHHELD_SOURCE_BODY, raw_internal


def test_point_search_legs_withhold_non_publishable_hybrids(
        tmp_path, monkeypatch):
    """#16965 / #3998: every shared Point search leg withholds hybrids.

    A ``(:Point:Source)`` and a ``(:Point:CustomPrivate)`` are not publishable
    by their WHOLE label set: none of the primary SDK / snapshot / BM25 legs may
    match them or leak their content/pointKind, while a plain ``(:Point)`` is
    preserved.  ``entity_type='document'`` is covered by the next test.
    """
    from tortoise import fallback_snapshot as fs
    from tortoise import search_engine as se
    from tortoise.embeddings import EmbeddingModel
    from tortoise.search_engine import reset_circuit_breakers, run_bm25_query

    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(
        EmbeddingModel, "get", staticmethod(lambda load_timeout=None: None))
    sdk = _sdk(tmp_path)
    try:
        proj = sdk._get_proj()
        proj.g._query(
            "CREATE (h:Point:Source {id:'hyb-pt-16965', is_operator:false, "
            "content:$hc, text:$ht, pointKind:'statement', "
            "url:'https://example.test/hyb-pt-16965'}), "
            "(x:Point:CustomPrivate {id:'priv-pt-16965', is_operator:false, "
            "content:$pc, pointKind:'decision'}), "
            "(p:Point {id:'plain-pt-16965', is_operator:false, "
            "content:$plain, pointKind:'statement'})",
            params={
                "hc": f"{POINT_TERM} {WITHHELD_POINT_HYBRID}",
                "ht": WITHHELD_POINT_HYBRID,
                "pc": f"{POINT_TERM} {WITHHELD_POINT_PRIVATE}",
                "plain": f"{POINT_TERM} plain point body",
            },
            read_only=False,
        )

        # 1. Primary SDK Point FTS/hybrid path (fetch_points hydration).
        hits = sdk._tortoise_fts_query(
            POINT_TERM, entity_type="point", limit=10, _lexical_only=True)
        ids = {h["id"] for h in hits}
        assert "plain-pt-16965" in ids, hits
        assert not ({"hyb-pt-16965", "priv-pt-16965"} & ids), hits
        rendered = repr(hits)
        assert WITHHELD_POINT_HYBRID not in rendered, hits
        assert WITHHELD_POINT_PRIVATE not in rendered, hits
        assert all(h.get("point_kind") == "statement" for h in hits), hits

        # 2. Degraded fallback snapshot corpus (build_snapshot + search_snapshot).
        fs._store.clear()
        snap = fs.build_snapshot(proj)
        assert snap is not None, "the snapshot did not build"
        snap_ids = {p["id"] for p in snap["points"]}
        assert "plain-pt-16965" in snap_ids, snap_ids
        assert not ({"hyb-pt-16965", "priv-pt-16965"} & snap_ids), snap_ids
        snap_hits = fs.search_snapshot(POINT_TERM, snap, limit=10)
        snap_hit_ids = {h["id"] for h in snap_hits}
        assert "plain-pt-16965" in snap_hit_ids, snap_hits
        assert not ({"hyb-pt-16965", "priv-pt-16965"} & snap_hit_ids), snap_hits
        snap_rendered = repr(snap_hits)
        assert WITHHELD_POINT_HYBRID not in snap_rendered, snap_hits
        assert WITHHELD_POINT_PRIVATE not in snap_rendered, snap_hits

        # 3. The in-process BM25 Point corpus.
        reset_circuit_breakers()
        try:
            bm25 = run_bm25_query(
                proj.g, POINT_TERM, entity_type="point", limit=10,
                excluded_statuses=())
        finally:
            reset_circuit_breakers()
        bm25_ids = {pid for pid, _ in bm25}
        assert "plain-pt-16965" in bm25_ids, bm25
        assert not ({"hyb-pt-16965", "priv-pt-16965"} & bm25_ids), bm25

        # 3b. The degraded legacy corpus path (snapshot unavailable).
        monkeypatch.setattr(se, "degradation_chain", lambda *a, **k: {})
        monkeypatch.setattr(fs, "get_or_build", lambda *a, **k: None)
        legacy = sdk._tortoise_fts_query(
            POINT_TERM, entity_type="point", limit=10)
        legacy_ids = {h["id"] for h in legacy}
        assert "plain-pt-16965" in legacy_ids, legacy
        assert not ({"hyb-pt-16965", "priv-pt-16965"} & legacy_ids), legacy
        assert WITHHELD_POINT_HYBRID not in repr(legacy), legacy
        assert WITHHELD_POINT_PRIVATE not in repr(legacy), legacy
    finally:
        fs._store.clear()
        sdk.close()


def test_document_search_legs_remain_unaffected_by_point_label_grading(
        tmp_path):
    """#16965 scope: ``entity_type='document'`` keeps its pre-fix search path."""
    from tortoise.search_engine import reset_circuit_breakers, run_bm25_query

    sdk = _sdk(tmp_path)
    try:
        proj = sdk._get_proj()
        proj.g._query(
            "CREATE (s:Source {url:'https://example.test/doc-16965', "
            "documentKind:'guide', _searchText:$text, title:'Doc 16965'})",
            params={"text": f"{DOC_TERM} document body"},
            read_only=False,
        )
        reset_circuit_breakers()
        try:
            bm25 = run_bm25_query(
                proj.g, DOC_TERM, entity_type="document", limit=10,
                excluded_statuses=())
        finally:
            reset_circuit_breakers()
        assert "https://example.test/doc-16965" in {pid for pid, _ in bm25}, bm25
        hits = sdk._tortoise_fts_query(
            DOC_TERM, entity_type="document", limit=10, _lexical_only=True)
        assert any(
            h.get("id") == "https://example.test/doc-16965" for h in hits), hits
    finally:
        sdk.close()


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
                       "content": WITHHELD_SOURCE_BODY,
                       "text": WITHHELD_SOURCE_BODY},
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
    assert WITHHELD_SOURCE_BODY not in repr(out), out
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
                       "objectKind": "goal",
                       "text": WITHHELD_SOURCE_BODY},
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
    assert WITHHELD_SOURCE_BODY not in repr(hybrid), hybrid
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
        "props": {"text": WITHHELD_SOURCE_BODY, "name": "SOURCE-14655"},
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
    assert WITHHELD_SOURCE_BODY not in repr(out), out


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


def test_point_hybrids_do_not_starve_limit_or_inflate_truncation(
        tmp_path, monkeypatch):
    """#16965: withheld hybrid ids must not consume the page or the total."""
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(
        EmbeddingModel, "get", staticmethod(lambda load_timeout=None: None))
    sdk = _sdk(tmp_path)
    try:
        proj = sdk._get_proj()
        withheld_a = "WITHHELD-HYBRID-STARVE-A-16965"
        withheld_b = "WITHHELD-HYBRID-STARVE-B-16965"
        proj.g._query(
            "CREATE (h1:Point:Source {id:'hyb-starve-a', is_operator:false, "
            "content:$h1, text:$h1t, pointKind:'statement', "
            "url:'https://example.test/hyb-starve-a'}), "
            "(h2:Point:CustomPrivate {id:'hyb-starve-b', is_operator:false, "
            "content:$h2, pointKind:'statement'}), "
            "(p1:Point {id:'plain-starve-a', is_operator:false, "
            "content:$p1, pointKind:'statement'}), "
            "(p2:Point {id:'plain-starve-b', is_operator:false, "
            "content:$p2, pointKind:'statement'})",
            params={
                "h1": f"{POINT_TERM} {withheld_a}",
                "h1t": withheld_a,
                "h2": f"{POINT_TERM} {withheld_b}",
                "p1": f"{POINT_TERM} first plain body",
                "p2": f"{POINT_TERM} second plain body",
            },
            read_only=False,
        )

        # 1. Lexical/FTS path at limit=1: the plain Point is returned even
        #    though two hybrids match, and the total counts plain rows only.
        trunc_fts: dict = {}
        fts_hits = sdk._tortoise_fts_query(
            POINT_TERM, entity_type="point", limit=1, _lexical_only=True,
            _truncation_out=trunc_fts)
        fts_ids = [h["id"] for h in fts_hits]
        assert len(fts_ids) == 1 and fts_ids[0].startswith("plain-starve-"), (
            fts_hits)
        assert withheld_a not in repr(fts_hits) and withheld_b not in repr(fts_hits)
        assert trunc_fts.get("truncated") is True, trunc_fts
        assert trunc_fts.get("total_available") == 2, trunc_fts

        # 2. Structural/kind path at limit=1: same contract.
        trunc_kind: dict = {}
        kind_hits = sdk._tortoise_fts_query(
            None, kind="statement", entity_type="point", limit=1,
            _truncation_out=trunc_kind)
        kind_ids = [h["id"] for h in kind_hits]
        assert len(kind_ids) == 1 and kind_ids[0].startswith("plain-starve-"), (
            kind_hits)
        assert withheld_a not in repr(kind_hits) and withheld_b not in repr(kind_hits)
        assert trunc_kind.get("truncated") is True, trunc_kind
        assert trunc_kind.get("total_available") == 2, trunc_kind
    finally:
        sdk.close()


def test_legacy_degraded_fallback_withholds_empty_and_idless_hybrids(
        tmp_path, monkeypatch):
    """#16965: the legacy corpus path drops empty-id and id-less hybrids too."""
    from tortoise import fallback_snapshot as fs
    from tortoise import search_engine as se
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(
        EmbeddingModel, "get", staticmethod(lambda load_timeout=None: None))
    sdk = _sdk(tmp_path)
    try:
        proj = sdk._get_proj()
        withheld_empty = "WITHHELD-EMPTY-ID-HYBRID-16965"
        withheld_idless = "WITHHELD-IDLESS-HYBRID-16965"
        proj.g._query(
            "CREATE (h1:Point:Source {id:'', is_operator:false, "
            "content:$h1, text:$h1t, pointKind:'statement', "
            "url:'https://example.test/empty-id-16965'}), "
            "(h2:Point:Source {is_operator:false, content:$h2, text:$h2t, "
            "pointKind:'statement', url:'https://example.test/idless-16965'}), "
            "(p:Point {id:'plain-legacy-16965', is_operator:false, "
            "content:$p, pointKind:'statement'})",
            params={
                "h1": f"{POINT_TERM} {withheld_empty}",
                "h1t": withheld_empty,
                "h2": f"{POINT_TERM} {withheld_idless}",
                "h2t": withheld_idless,
                "p": f"{POINT_TERM} plain legacy body",
            },
            read_only=False,
        )
        monkeypatch.setattr(se, "degradation_chain", lambda *a, **k: {})
        monkeypatch.setattr(fs, "get_or_build", lambda *a, **k: None)

        hits = sdk._tortoise_fts_query(
            POINT_TERM, entity_type="point", limit=10)
        ids = [h["id"] for h in hits]
        assert "plain-legacy-16965" in ids, hits
        assert "" not in ids, hits
        assert withheld_empty not in repr(hits), hits
        assert withheld_idless not in repr(hits), hits

        # Label-read error on the legacy query fails CLOSED and marks the read
        # incomplete instead of serving the ungraded corpus.
        orig_query = sdk._query

        def _broken_label_query(*args, **kwargs):
            if kwargs.get("_publishable_only"):
                raise RuntimeError("label read failed")
            return orig_query(*args, **kwargs)

        monkeypatch.setattr(sdk, "_query", _broken_label_query)
        trunc: dict = {}
        broken_hits = sdk._tortoise_fts_query(
            POINT_TERM, entity_type="point", limit=10,
            _truncation_out=trunc)
        assert broken_hits == [], broken_hits
        assert trunc.get("truncated") is True, trunc
        assert withheld_empty not in repr(broken_hits), broken_hits
        assert withheld_idless not in repr(broken_hits), broken_hits
    finally:
        sdk.close()


def test_record_fault_in_fails_closed_on_label_read_error(
        tmp_path, monkeypatch):
    """#16965: a failed label lookup blocks record fault-in and marks incomplete."""
    from tortoise import sdk as sdk_mod
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(
        EmbeddingModel, "get", staticmethod(lambda load_timeout=None: None))

    def _fake_searcher(_sdk=None, hit_props=None, **_kw):
        def _search(entity_type, query, limit, excluded_statuses=None, *,
                    keep_numeric=False, expansion_terms=None):
            if hit_props is not None:
                hit_props["hyb-rf-16965"] = {
                    "content": "WITHHELD-FAULT-IN-16965",
                    "pointKind": "statement",
                    "status": "live",
                }
            return [("hyb-rf-16965", 1.0)]
        return _search

    monkeypatch.setattr(sdk_mod, "_record_lexical_searcher", _fake_searcher)
    monkeypatch.setattr(
        sdk_mod, "_record_vector_searcher",
        lambda *a, **k: None)
    # If the hybrid ever reaches fault-in, this deliberately returns a marker.
    monkeypatch.setattr(
        sdk_mod, "_fault_in_missing",
        lambda *a, **k: {"hyb-rf-16965": {
            "content": "WITHHELD-FAULT-IN-LEAK-16965",
            "kind": "statement", "status": "live"}})
    sdk = _sdk(tmp_path)
    try:
        proj = sdk._get_proj()
        orig_ro = proj.g.ro_query

        def _broken_label_ro(self, cypher, *args, **kwargs):
            if "RETURN n.id, labels(n)" in cypher:
                raise RuntimeError("label read failed")
            return orig_ro(cypher, *args, **kwargs)

        # 0. Healthy cold control: the label read resolves the record
        #    candidate, so the fail-closed arm below is non-vacuous.
        control = sdk._tortoise_fts_query(
            POINT_TERM, entity_type="point", limit=10)
        assert [h["id"] for h in control] == ["hyb-rf-16965"], control

        # 1. Cold record candidate: graph does not hold it, label lookup errors
        #    → blocked, incomplete truncation, no record content.
        monkeypatch.setattr(
            type(proj.g), "ro_query", _broken_label_ro, raising=False)
        trunc: dict = {}
        cold_hits = sdk._tortoise_fts_query(
            POINT_TERM, entity_type="point", limit=10,
            _truncation_out=trunc)
        assert cold_hits == [], cold_hits
        assert "WITHHELD-FAULT-IN-LEAK-16965" not in repr(cold_hits), cold_hits
        assert trunc.get("truncated") is True, trunc
        assert trunc.get("_exact") is False, trunc

        # 2. Resident hybrid unseen by the primary fetch: same fail-closed path.
        proj.g._query(
            "CREATE (h:Point:Source {id:'hyb-rf-16965', is_operator:false, "
            "content:$c, text:$c, pointKind:'statement', "
            "url:'https://example.test/hyb-rf-16965'})",
            params={"c": f"{POINT_TERM} WITHHELD-RESIDENT-HYBRID-16965"},
            read_only=False,
        )
        resident_hits = sdk._tortoise_fts_query(
            POINT_TERM, entity_type="point", limit=10)
        assert resident_hits == [], resident_hits
        assert "WITHHELD-FAULT-IN-LEAK-16965" not in repr(resident_hits), (
            resident_hits)
        assert "WITHHELD-RESIDENT-HYBRID-16965" not in repr(resident_hits), (
            resident_hits)
    finally:
        sdk.close()


def test_build_snapshot_fails_closed_on_malformed_label_rows(monkeypatch):
    """#16965: snapshot grading drops malformed/hybrid label rows."""
    from tortoise import fallback_snapshot as fs
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(
        EmbeddingModel, "get", staticmethod(lambda load_timeout=None: None))

    class _Result:
        def __init__(self, rows):
            self.result_set = rows

    payload = ["p-ok", "content", "statement", "live", False, "", False,
               "", ""]
    rows = [
        [*payload, ["Point"]],
        [*payload, ["Point", "Source"]],
        [*payload, [""]],
        [*payload, [1]],
        [*payload, "Point"],
        payload,          # 9 columns: no labels column
        ["only-one-col"],  # malformed 1-column row
    ]

    class _Graph:
        def query(self, cypher, params=None, timeout=None):
            if "RETURN count(n)" in cypher:
                return _Result([[len(rows)]])
            return _Result(rows)

    class _Proj:
        g = _Graph()

    snap = fs.build_snapshot(_Proj())
    assert snap is not None
    assert [p["id"] for p in snap["points"]] == ["p-ok"], snap["points"]
