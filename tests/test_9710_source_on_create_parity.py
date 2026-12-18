"""#9710 — `Source`'s `ON CREATE` record→cache parity.

`projection/entities.py::_upsert_source` writes create-time properties the
record row cannot carry verbatim (a copy of `url`, a normalised URL, the URL
alias list, constant defaults, and the `$stub_completion`-suppressed creator
ordinal/identifier). `cache_projection.node_from_row` therefore derives them
through ONE declared per-label rule (`cache_projection._ON_CREATE_ROW_RULES`)
instead of scattering ad-hoc defaults.

Measured contract:
  * a SPARSE Source row (`url`/`id` set, optional columns NULL) materialises
    the values the live fold writes on CREATE;
  * a POPULATED row keeps every explicit value;
  * a STUB-COMPLETION row (`stub_completion=True`, recorded as the record-only
    column from the journal's `_stub_completion` flag) does NOT gain the
    creator-only `version`/`externalId`;
  * `Object`/`Subject` explicit `createdAt` is preserved and an absent write
    instant is never fabricated (it is the volatile rebuild clock).
"""
from __future__ import annotations

from tortoise import cache_projection as cp
from tortoise import record_projection as rp
from tortoise.source_identity import normalize_source_url


def test_sparse_source_row_matches_the_folds_on_create_props():
    source_id = "src_sparse_9710"
    url = "https://example.test/a?utm_source=x"
    node = cp.node_from_row(
        "Source", {"id": source_id, "url": url, "stub_completion": False, "props": {}})
    props = node.props

    assert props["id"] == source_id
    assert props["title"] == url
    assert props["canonicalUrl"] == normalize_source_url(url)
    assert props["urlAliases"] == [url]
    assert props["contentHash"] == ""
    assert props["sourceKind"] == "document"
    # `version` is deliberately NOT derived: the ordinal after a hash-diff
    # bump is not decidable from the row (#9710 residual).
    assert "version" not in props
    assert props["externalId"] == ""
    # Non-session rows never gain the session-only flag.
    assert "is_episodic" not in props


def test_populated_source_row_preserves_every_explicit_value():
    explicit = {
        "id": "src_full_9710",
        "url": "https://example.test/a",
        "title": "Explicit title",
        "canonical_url": "https://example.test/canonical",
        "url_aliases": ["https://example.test/alias"],
        "content_hash": "explicit-hash",
        "version": 7,
        "external_id": "ext-9710",
        "source_kind": "web",
        "is_episodic": False,
        "stub_completion": False,
    }
    props = cp.node_from_row("Source", {**explicit, "props": {}}).props

    assert props["title"] == explicit["title"]
    assert props["canonicalUrl"] == explicit["canonical_url"]
    assert props["urlAliases"] == explicit["url_aliases"]
    assert props["contentHash"] == explicit["content_hash"]
    assert props["version"] == explicit["version"]
    assert props["externalId"] == explicit["external_id"]
    assert props["sourceKind"] == explicit["source_kind"]
    assert props["is_episodic"] is explicit["is_episodic"]


def test_the_session_prefix_rule_applies_only_on_the_stub_completion_arm():
    """`_mint_source_stub` (TRUE) writes `agentSession` + `is_episodic` for
    a `session:` ref; `_upsert_source` (FALSE creator) writes neither — its
    silent `sourceKind` default is `document` even for a `session:` URL and
    it never writes `is_episodic`."""
    session_id = "session:s-parity-9710"
    stub = cp.node_from_row(
        "Source", {"id": "src_sess_9710", "url": session_id,
                   "stub_completion": True, "props": {}}).props
    assert stub["sourceKind"] == "agentSession"
    assert stub["is_episodic"] is True

    creator = cp.node_from_row(
        "Source", {"id": "src_sess_9710", "url": session_id,
                   "stub_completion": False, "props": {}}).props
    assert creator["sourceKind"] == "document"
    assert "is_episodic" not in creator


def test_a_stub_completion_row_does_not_gain_creator_only_defaults():
    """The record row carries the discriminator the journal payload states.

    `sdk._materialize_session_source` emits `_stub_completion=True`; the record
    layer stores it on the record-only `public.source.stub_completion` column
    (never the props tail or a node property) so `node_from_row` can suppress
    the fold's creator-only `version`/`externalId` defaults exactly as
    `_upsert_source` does on `$stub_completion`.
    """
    record = {
        "type": "SourceCreated", "ts": "2026-12-18T00:00:00Z",
        "id": "src_stub_9710", "url": "session:s-stub-9710",
        "sourceKind": "agentSession", "contentHash": "h-stub",
        "_stub_completion": True,
    }
    statements = rp.mutations_for(record, org_id="org-9710", graph_id="graph-9710")
    upsert = next(s for s in statements
                  if s.sql.startswith("INSERT INTO public.source ("))
    bound = dict(zip(upsert.param_columns, upsert.params, strict=True))
    assert bound["stub_completion"] is True
    # The transport key itself never reaches the props tail.
    assert "_stub_completion" not in bound["props"]

    row = {
        "id": "src_stub_9710", "url": "session:s-stub-9710",
        "source_kind": "agentSession", "content_hash": "h-stub",
        "stub_completion": True, "props": {},
    }
    props = cp.node_from_row("Source", row).props
    assert "version" not in props, "a stub completion gained a version ordinal"
    assert "externalId" not in props, "a stub completion gained an externalId"
    # The copies the fold writes for BOTH arms are still supplied.
    assert props["title"] == row["url"]
    assert props["canonicalUrl"] == normalize_source_url(row["url"])
    assert props["urlAliases"] == [row["url"]]
    assert props["sourceKind"] == "agentSession"
    assert props["is_episodic"] is True


def test_an_explicit_created_at_is_preserved_and_an_absent_one_is_not_fabricated():
    """`createdAt = coalesce($ca, $now)` is the write/rebuild instant.

    A stored instant must survive the projection; an absent one has no record
    home and must stay absent (it is the volatile rebuild clock, not a value
    the loader may invent — #9710 body).
    """
    object_props = cp.node_from_row(
        "Object", {"id": "obj-9710", "name": "Widget",
                   "created_at": "2026-01-02T03:04:05Z", "props": {}}).props
    assert object_props["createdAt"] == "2026-01-02T03:04:05Z"

    subject_props = cp.node_from_row(
        "Subject", {"id": "sub-9710", "name": "Team",
                    "created_at": "2026-06-07T08:09:10Z", "props": {}}).props
    assert subject_props["createdAt"] == "2026-06-07T08:09:10Z"

    absent_object = cp.node_from_row(
        "Object", {"id": "obj-9710-absent", "name": "Widget", "props": {}}).props
    assert "createdAt" not in absent_object
    absent_subject = cp.node_from_row(
        "Subject", {"id": "sub-9710-absent", "name": "Team", "props": {}}).props
    assert "createdAt" not in absent_subject


def test_a_document_created_row_does_not_gain_the_upsert_source_defaults():
    """`DocumentCreated` is a DIFFERENT writer — its row states no marker arm.

    `_upsert_document` writes neither `externalId` nor a hash-less
    `contentHash`, so a `DocumentCreated` row (marker NULL/absent) must not
    inherit `_upsert_source`'s creator-only defaults.
    """
    record = {"type": "DocumentCreated", "ts": "2026-12-18T00:00:00Z",
              "id": "doc-9710", "url": "doc-9710"}
    statements = rp.mutations_for(record, org_id="org-9710", graph_id="graph-9710")
    upsert = next(s for s in statements
                  if s.sql.startswith("INSERT INTO public.source ("))
    assert "stub_completion" not in upsert.param_columns

    row = {"id": "doc-9710", "url": "doc-9710", "source_kind": "document",
           "document_kind": "", "stub_completion": None, "props": {}}
    props = cp.node_from_row("Source", row).props
    assert "externalId" not in props
    assert "contentHash" not in props
    # Nor the `title=url` copy `_upsert_source` writes: `_upsert_document`
    # writes `title=coalesce($title, s.title)` with NO url fallback, so a
    # title-less document's live node carries no title at all.
    assert "title" not in props
    # `urlAliases` IS writer-shared: `_upsert_document` stamps it from the URL.
    assert props["urlAliases"] == ["doc-9710"]


def test_the_stub_marker_column_is_only_written_from_a_bool_source_created():
    """`DocumentCreated`/`SourceVersioned`/non-bool markers stay NULL."""
    for record in (
        {"type": "DocumentCreated", "ts": "T", "id": "doc_gate_9710",
         "url": "doc_gate_9710", "_stub_completion": True},
        {"type": "SourceVersioned", "ts": "T", "id": "src_gate_9710",
         "url": "https://x.test/a", "_stub_completion": True},
        {"type": "SourceCreated", "ts": "T", "id": "src_gate2_9710",
         "url": "https://x.test/a", "_stub_completion": None},
    ):
        stmts = rp.mutations_for(record, org_id="o", graph_id="g")
        stmt = next(x for x in stmts
                    if x.sql.startswith("INSERT INTO public.source ("))
        assert "stub_completion" not in stmt.param_columns, record


def test_parity_does_not_explain_a_record_STATED_title_as_a_derived_default():
    """The #9710 parity explainer must consult the RECORD row's silence: a
    record that explicitly states `title` / `canonical_url` cannot have the
    cache's missing or contradictory value explained away as a fold default."""
    from tortoise import record_serve as rs

    url = "https://example.test/a"
    # Cache lacks a title the record explicitly stated -> a real gap.
    missing = rs.parity_difference(
        {"id": "src_x", "url": url},
        {"id": "src_x", "url": url, "title": url,
         "stub_completion": False},
        label="Source")
    assert not missing.clean, missing.as_dict()
    assert "title" in missing.invented, missing.as_dict()

    # Cache derived canonicalUrl/sourceKind against a record that STATED
    # different values -> unexplained, not explained.
    divergent = rs.parity_difference(
        {"id": "src_x", "url": url,
         "canonicalUrl": normalize_source_url(url),
         "sourceKind": "document"},
        {"id": "src_x", "url": url,
         "canonical_url": "https://explicit.example/other",
         "source_kind": "web", "stub_completion": False},
        label="Source")
    assert not divergent.clean, divergent.as_dict()
    assert "canonicalUrl" in divergent.unexplained_missing, divergent.as_dict()
    assert "sourceKind" in divergent.unexplained_missing, divergent.as_dict()


def test_creator_record_states_the_creator_arm_and_the_marker_is_sticky():
    """#9710 review: the stated marker arm is payload-driven, not type-guessed.

    A creator `SourceCreated` states `_stub_completion=False` (the CREATE arm);
    a payload `stub_completion` spelling cannot write the record column; and
    the conflict update is first-stated-wins so a later stub completion cannot
    strip a creator node's `version`/`externalId`.
    """
    record = {"type": "SourceCreated", "ts": "2026-12-18T00:00:00Z",
              "id": "src_creator_9710", "url": "https://example.test/doc",
              "_stub_completion": False}
    statements = rp.mutations_for(record, org_id="org-9710", graph_id="graph-9710")
    upsert = next(s for s in statements
                  if s.sql.startswith("INSERT INTO public.source ("))
    bound = dict(zip(upsert.param_columns, upsert.params, strict=True))
    assert bound["stub_completion"] is False
    assert ("stub_completion = CASE "
            "WHEN source.stub_completion IS NOT NULL "
            "THEN source.stub_completion "
            "WHEN EXCLUDED.stub_completion IS FALSE THEN FALSE "
            "ELSE NULL END") in upsert.sql

    for forged in (
        {"type": "DocumentCreated", "ts": "2026-12-18T00:00:00Z",
         "id": "doc_forge_9710", "url": "doc_forge_9710",
         "stub_completion": True},
        {"type": "SourceVersioned", "ts": "2026-12-18T00:00:00Z",
         "id": "src_forge_9710", "url": "https://example.test/doc",
         "stubCompletion": True},
        {"type": "SourceCreated", "ts": "2026-12-18T00:00:00Z",
         "id": "src_forge_case_9710", "url": "https://example.test/doc",
         "StubCompletion": True},
    ):
        stmts = rp.mutations_for(forged, org_id="org-9710",
                                  graph_id="graph-9710")
        stmt = next(x for x in stmts
                    if x.sql.startswith("INSERT INTO public.source ("))
        assert "stub_completion" not in stmt.param_columns, forged
        bound = dict(zip(stmt.param_columns, stmt.params, strict=True))
        assert "stub_completion" not in bound["props"], forged


def test_the_sdk_states_the_creator_arm_on_create_and_not_on_match(tmp_path):
    """The creator emission carries `_stub_completion=False`; the ON-MATCH
    `SourceCreated` (an existing node) states no marker."""
    import json

    from tortoise.sdk import TortoiseSDK

    log_path = tmp_path / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "tortoise.db"), event_log_path=log_path)
    url = "https://example.test/sdk-creator-9710"
    sdk.register_source(url, "web")
    sdk.register_source(url, "web", summary="a new summary")
    created = [json.loads(line) for line in log_path.read_text().splitlines()
               if json.loads(line).get("type") == "SourceCreated"]
    assert created and created[0].get("_stub_completion") is False
    assert len(created) >= 2 and "_stub_completion" not in created[1]


def test_a_versioned_source_row_never_gains_a_derived_version_one():
    """A re-polled Source row has NULL version + a new hash; the live fold
    holds version 2+. Deriving 1 would be a wrong value, not parity."""
    from tortoise.record_serve import parity_difference

    row = {"id": "src_versioned_9710", "url": "https://example.test/doc",
           "content_hash": "h2", "stub_completion": False, "props": {}}
    props = cp.node_from_row("Source", row).props
    assert "version" not in props
    assert not cp.fold_on_create_derived_default(
        "Source", "version", 1, {**row, **props})
    diff = parity_difference({**props, "version": 2}, dict(row), label="Source")
    assert "version" in diff.unexplained_missing, diff.as_dict()


def test_an_entity_mutated_state_cannot_write_the_record_only_marker():
    """#9710 review: the EntityMutated state map has no record-only strip of
    its own unless the patch path adds it."""
    record = {"type": "EntityMutated", "ts": "T", "id": "src_mut_9710",
              "label": "Source", "op": "revise",
              "state": {"stub_completion": True, "stubCompletion": True,
                        "StubCompletion": True,
                        "title": "t", "url": "https://example.test/doc"}}
    statements = rp.mutations_for(record, org_id="o", graph_id="g")
    for stmt in statements:
        assert "stub_completion" not in stmt.param_columns, stmt.sql
        if stmt.param_columns and len(stmt.param_columns) == len(stmt.params):
            bound = dict(zip(stmt.param_columns, stmt.params, strict=True))
            props_tail = bound.get("props")
            assert not (isinstance(props_tail, dict)
                        and "stub_completion" in str(props_tail)), stmt.sql


def test_an_entity_mutated_state_keeps_the_legitimate_event_id_property():
    """The stub-marker guard must not collaterally drop a legitimate `eventId`
    state key (snake-collides with the envelope `event_id` record-only key)."""
    point = rp.mutations_for(
        {"type": "EntityMutated", "ts": "T", "id": "p_ev_9710",
         "label": "Point", "op": "revise",
         "state": {"eventId": "ev_authorable", "content": "c"}},
        org_id="o", graph_id="g")
    point_written = {col for stmt in point for col in stmt.param_columns}
    point_values = {p for stmt in point for p in stmt.params}
    assert "event_id" in point_written, point
    assert "ev_authorable" in point_values, point
    source = rp.mutations_for(
        {"type": "EntityMutated", "ts": "T", "id": "src_ev_9710",
         "label": "Source", "op": "revise",
         "state": {"eventId": "ev_authorable", "url": "https://x.test/a"}},
        org_id="o", graph_id="g")
    source_written = {col for stmt in source for col in stmt.param_columns}
    assert "event_id" in source_written, source
