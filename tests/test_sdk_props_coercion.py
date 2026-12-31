"""Tests for SDK props coercion (#218) and cloud URI scheme support.

Covers:
- _coerce_props: nested props= dict flattening (MCP-style vs SDK-style calls)
- create_point / update_point / entity CRUD accepting nested props= dict
- from_uri scheme normalization: redis:// + rediss:// accepted (cloud URIs)
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001
from tortoise.sdk import TortoiseSDK, _coerce_props
from tortoise.projection import _validate_uri_scheme, _SUPPORTED_URI_SCHEMES


@pytest.fixture
def sdk():
    """SDK with temp database. Closed after test."""
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_props_test_"), "test.db")
    sdk = TortoiseSDK(db_path)
    yield sdk
    sdk.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


# ── _coerce_props unit tests ──────────────────────────────────────────

class TestCoerceProps:
    def test_nested_dict_flattened(self):
        props = {"props": {"topic": "debug", "status": "live"}, "authoredBy": "x"}
        result = _coerce_props(props)
        assert result == {"topic": "debug", "status": "live", "authoredBy": "x"}
        assert "props" not in result

    def test_explicit_top_level_kwarg_wins_over_nested(self):
        # Explicit kwargs are the caller's more specific intent (Qwen gate).
        props = {"topic": "outer", "props": {"topic": "inner"}}
        assert _coerce_props(props) == {"topic": "outer"}

    def test_nested_dict_adds_new_keys(self):
        props = {"topic": "outer", "props": {"status": "live"}}
        assert _coerce_props(props) == {"topic": "outer", "status": "live"}

    def test_props_none_is_noop(self):
        props = {"props": None, "authoredBy": "x"}
        assert _coerce_props(props) == {"authoredBy": "x"}

    def test_flattened_kwargs_unchanged(self):
        props = {"topic": "debug", "authoredBy": "x"}
        assert _coerce_props(props) == props

    def test_scalar_props_preserved(self):
        # A string-valued 'props' is a legal scalar property — keep it.
        props = {"props": "literal-scalar"}
        assert _coerce_props(props) == {"props": "literal-scalar"}

    def test_empty_input(self):
        assert _coerce_props({}) == {}


# ── create_point nested props= acceptance ─────────────────────────────

class TestCreatePointProps:
    def test_create_point_accepts_nested_props_dict(self, sdk):
        p = sdk._create_point(
            "statement", "nested props test",
            authoredBy="test",
            props={"topic": "props-coercion", "confidence_tier": "high"},
        )
        assert p["pointKind"] == "statement"
        assert p["topic"] == "props-coercion"
        assert p["confidence_tier"] == "high"
        assert p["authoredBy"] == "test"
        assert "props" not in p or not isinstance(p.get("props"), dict)

    def test_create_point_flattened_kwargs_still_works(self, sdk):
        p = sdk._create_point(
            "statement", "flattened kwargs test",
            topic="props-coercion", confidence_tier="low",
        )
        assert p["topic"] == "props-coercion"
        assert p["confidence_tier"] == "low"

    def test_create_point_props_none(self, sdk):
        p = sdk._create_point("statement", "props none test", props=None)
        assert p["pointKind"] == "statement"

    def test_create_point_dedup_with_nested_props(self, sdk):
        content = "dedup nested props test"
        first = sdk._create_point("statement", content, dedup=True, props={"topic": "a"})
        second = sdk._create_point("statement", content, dedup=True, props={"topic": "b"})
        assert first["id"] == second["id"]


# ── update_point + entity CRUD ────────────────────────────────────────

class TestUpdateAndEntityProps:
    def test_update_point_accepts_nested_props_dict(self, sdk):
        p = sdk._create_point("statement", "update target", status="draft")
        updated = sdk._update_point(p["id"], props={"topic": "updated-via-props"})
        assert updated.get("topic") == "updated-via-props"

    def test_create_object_accepts_nested_props_dict(self, sdk):
        # Coercion must accept the MCP-style nested dict without raising
        # ("Property values can only be of primitive types").
        obj = sdk._create_object(
            "Test Product", "product",
            props={"tier": "free", "custodian": "pm"},
        )
        assert obj.get("name") == "Test Product"
        assert obj.get("objectKind") == "product"


# ── search_keys flattening parity across the write paths (#5482) ──────

class TestSearchKeysFlattenedOnEveryWritePath:
    """``search_keys`` must be stored FLAT on a Point by EVERY writer.

    FalkorDB's fulltext index does not index array-valued properties, so a
    Point whose ``search_keys`` is a list is permanently unfindable by
    ``queryNodes`` — while the write reports success. #5482 fixed the generic
    entity surface (``update_entity``, the ``surface.update_entity`` MCP tool),
    which wrote caller props straight through ``SET n += $props``; #8006 fixed
    the last door, ``EventAPI.add_point`` (the E3 producer seam), whose
    list-valued ``search_keys`` was dropped OUTRIGHT by the projection's
    undeclared-list policy, so the node held nothing at all.

    All three doors now share ONE implementation of the rule —
    ``projection/entities.py::flatten_search_keys_prop``, applied on the shared
    Point writer so the live write and the rebuild replay agree.
    """

    @staticmethod
    def _stored(sdk, pid):
        """The RAW graph value of ``search_keys`` — not the SDK's rendering of
        it, because the defect is precisely a mismatch between the two."""
        rows = sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) RETURN n.search_keys",
            params={"id": pid},
        ).result_set
        return rows[0][0] if rows else None

    def test_update_entity_flattens_a_list_search_keys(self, sdk):
        """The defect: a list landed as an ARRAY, so FTS could never match it."""
        p = sdk._create_point("statement", "flatten target",
                             search_keys=["alpha", "beta"])
        sdk.update_knowledge(p["id"], search_keys=["gamma", "delta"])
        stored = self._stored(sdk, p["id"])
        assert stored == "gamma delta", (
            "update_entity must flatten search_keys to a space-joined string "
            f"exactly as create_point/update_point do; got {stored!r}")

    def test_an_empty_list_omits_the_key_rather_than_clearing_it(self, sdk):
        """``_flatten_search_keys_prop`` POPS an empty/blank list, so the key is
        omitted from the write and any stored value is left ALONE — it does not
        clear it. Pinned on BOTH update paths, because \"a blank list never
        writes the key\" is the convention all three writers share and the pop
        is easy to misread as a clear.
        """
        p = sdk._create_point("statement", "empty-list target",
                             search_keys="keepme")
        sdk.update_knowledge(p["id"], search_keys=[])
        assert self._stored(sdk, p["id"]) == "keepme"
        sdk._update_point(p["id"], search_keys=[])
        assert self._stored(sdk, p["id"]) == "keepme"

    def test_update_entity_leaves_a_flat_string_alone(self, sdk):
        """No-op for scalars — flattening must not rewrite a flat value."""
        p = sdk._create_point("statement", "scalar target")
        sdk.update_knowledge(p["id"], search_keys="already flat")
        assert self._stored(sdk, p["id"]) == "already flat"

    def test_the_other_two_paths_are_the_parity_baseline(self, sdk):
        """Pin the two paths that already flattened, so the parity claim above
        is checked AGAINST them rather than asserted from them."""
        p = sdk._create_point("statement", "parity create",
                             search_keys=["one", "two"])
        assert self._stored(sdk, p["id"]) == "one two"
        sdk._update_point(p["id"], search_keys=["three", "four"])
        assert self._stored(sdk, p["id"]) == "three four"


class TestEventApiDoorFlattensSearchKeys:
    """#8006: the ``EventAPI.add_point`` door — the E3 producer seam every
    extractor / mining / CLI caller mirrors — must store the SAME flat graph
    form as the SDK doors.

    Defect (measured, pre-fix): the projection's list policy in
    ``_persist_extra_props`` drops undeclared lists BEFORE the declared-key
    check, and ``_POINT_LIST_PROPS`` is EMPTY (an ARRAY is not fulltext-
    indexed, so populating it would re-mint #5482, not fix it). With the
    flatten rule living on the SDK doors alone, this door stored NOTHING and
    logged one WARNING — the write reported success while the Point was
    unfindable by its own aliases.
    """

    @staticmethod
    def _stored(sdk, pid):
        rows = sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) RETURN n.search_keys",
            params={"id": pid},
        ).result_set
        return rows[0][0] if rows else None

    @staticmethod
    def _api(sdk, log_dir):
        from tortoise.api import EventAPI, provenance
        from tortoise.log import EventLog
        log_path = os.path.join(log_dir, "events.jsonl")
        api = EventAPI(EventLog(log_path), initiated_by="extractor",
                       projection=sdk._get_proj())
        return api, provenance, log_path

    def test_the_door_stores_the_flat_string_not_nothing(self, sdk, tmp_path):
        """The defect: the node held NO ``search_keys`` at all."""
        api, provenance, _ = self._api(sdk, str(tmp_path))
        pid = api.add_point("statement", provenance("doc.txt", [0, 5], "q"),
                            pointKind="statement",
                            search_keys=["alpha", "beta"])
        assert self._stored(sdk, pid) == "alpha beta"

    def test_the_stored_point_is_findable_by_its_aliases(self, sdk, tmp_path):
        """The user-visible consequence, and the reason the flat STRING (not
        an array) is the contract: FalkorDB's fulltext index does not index
        array-valued props, so a Point whose alias never matched was invisible
        to ``queryNodes`` while the write reported success."""
        api, provenance, _ = self._api(sdk, str(tmp_path))
        pid = api.add_point("statement", provenance("doc.txt", [0, 5], "q"),
                            pointKind="statement",
                            search_keys=["zetatoken", "beta"])
        hits = sdk._get_proj().g.query(
            "CALL db.idx.fulltext.queryNodes('Point', 'zetatoken') "
            "YIELD node RETURN node.id").result_set
        assert pid in [r[0] for r in hits], (pid, hits)

    def test_a_rebuild_restores_the_same_value(self, sdk, tmp_path):
        """LIVE == REPLAY (#330). This is the half a write-door-only fix would
        miss: the rebuild reads the journal payload, which keeps E3's list
        spelling, so the flatten rule has to live on the shared writer that
        both the live apply and the replay call."""
        api, provenance, _ = self._api(sdk, str(tmp_path))
        pid = api.add_point("statement", provenance("doc.txt", [0, 5], "q"),
                            pointKind="statement",
                            search_keys=["alpha", "beta"])
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert self._stored(sdk, pid) == "alpha beta"

    def test_the_journal_keeps_the_e3_list_spelling(self, sdk, tmp_path):
        """The normalization is DERIVED, never recorded: E3's canonical
        payload pins ``list[str]`` (``commit_schema``), and the graph value is
        computed from it. An in-place mutation of the payload would write the
        flattened string into the journal, so every replay would depend on a
        value the contract says is an input, not an output."""
        from tortoise.log import EventLog
        api, provenance, log_path = self._api(sdk, str(tmp_path))
        api.add_point("statement", provenance("doc.txt", [0, 5], "q"),
                      pointKind="statement",
                      search_keys=["alpha", "beta"])
        payloads = [ev["point"] for ev in EventLog(log_path).read_all()
                    if ev.get("type") == "PointAdded"]
        assert payloads and payloads[0]["search_keys"] == ["alpha", "beta"]

    def test_a_blank_list_writes_no_property(self, sdk, tmp_path):
        """E3's ``or None`` convention, on THIS door too: a blank list is
        popped, so the property is omitted rather than written as an empty
        string (the pre-E3 shape)."""
        api, provenance, _ = self._api(sdk, str(tmp_path))
        pid = api.add_point("statement", provenance("doc.txt", [0, 5], "q"),
                            pointKind="statement", search_keys=[])
        assert self._stored(sdk, pid) is None

    def test_a_flat_string_is_left_alone(self, sdk, tmp_path):
        """No-op for scalars — the shared writer must not rewrite a value the
        SDK doors already normalized."""
        api, provenance, _ = self._api(sdk, str(tmp_path))
        pid = api.add_point("statement", provenance("doc.txt", [0, 5], "q"),
                            pointKind="statement",
                            search_keys="already flat")
        assert self._stored(sdk, pid) == "already flat"

    def test_the_caller_payload_is_not_mutated(self, sdk, tmp_path):
        """The normalization returns a COPY — a direct ``EventAPI`` caller
        keeps the list it passed (E3's spelling), so it can re-use or inspect
        it after the write."""
        api, provenance, _ = self._api(sdk, str(tmp_path))
        keys = ["alpha", "beta"]
        api.add_point("statement", provenance("doc.txt", [0, 5], "q"),
                      pointKind="statement", search_keys=keys)
        assert keys == ["alpha", "beta"]


# ── Entity arbitrary props persistence (#228) ─────────────────────────

class TestEntityPropsPersisted:
    """Regression: entity CRUD must persist arbitrary caller-supplied props."""

    def test_create_object_persists_arbitrary_props(self, sdk):
        obj = sdk._create_object(
            "Arbitrary Widget", "product",
            tier="premium", custodian="alice", region="us-east-1",
        )
        assert obj.get("name") == "Arbitrary Widget"
        assert obj.get("objectKind") == "product"
        assert obj.get("tier") == "premium"
        assert obj.get("custodian") == "alice"
        assert obj.get("region") == "us-east-1"
        # #2600 (SD-2): 'owner' is a RESERVED actor key — a caller-supplied
        # value is stripped with a warning and never stored. Pin the negative
        # here so the two contracts (#228 arbitrary props vs #2600 reserved
        # actor claims) cannot silently re-collide.
        assert obj.get("owner") is None

    def test_create_object_nested_props_dict_persists(self, sdk):
        """MCP-style nested props= dict also persists arbitrary props (#228)."""
        obj = sdk._create_object(
            "Nested Props Widget", "product",
            props={"tier": "free", "custodian": "pm", "env": "staging"},
        )
        assert obj.get("tier") == "free"
        assert obj.get("custodian") == "pm"
        assert obj.get("env") == "staging"

    def test_create_subject_persists_arbitrary_props(self, sdk):
        subj = sdk._create_subject(
            "charlie", "engineer",
            level="senior", team="infra", location="remote",
        )
        assert subj.get("name") == "charlie"
        assert subj.get("subjectKind") == "engineer"
        assert subj.get("level") == "senior"
        assert subj.get("team") == "infra"
        assert subj.get("location") == "remote"

    def test_create_document_persists_arbitrary_props(self, sdk):
        doc = sdk._create_document(
            "Meeting Notes", "notes",
            project="tortoise", reviewer="bob", priority=1,
        )
        assert doc.get("title") == "Meeting Notes"
        assert doc.get("documentKind") == "notes"
        assert doc.get("project") == "tortoise"
        assert doc.get("reviewer") == "bob"
        assert doc.get("priority") == 1

    def test_create_event_persists_arbitrary_props(self, sdk):
        ev = sdk._create_event(
            "code-review", "review",
            severity="medium", sprint="S42",
        )
        assert ev.get("name") == "code-review"
        assert ev.get("eventKind") == "review"
        assert ev.get("severity") == "medium"
        assert ev.get("sprint") == "S42"

    def test_update_entity_persists_arbitrary_props(self, sdk):
        obj = sdk._create_object("Updatable", "component")
        obj_id = obj.get("id") or obj.get("eventId")
        updated = sdk.update_knowledge(obj_id, tier="enterprise", sla="99.9")
        assert updated.get("tier") == "enterprise"
        assert updated.get("sla") == "99.9"

    def test_roundtrip_get_entity_returns_arbitrary_props(self, sdk):
        """Props survive full round-trip: create → get_entity."""
        obj = sdk._create_object("Roundtrip", "Object", flavor="spicy", heat=10)
        obj_id = obj.get("id") or obj.get("eventId")
        fetched = sdk.get_entity(obj_id)
        assert fetched.get("flavor") == "spicy"
        assert fetched.get("heat") == 10

    def test_arbitrary_props_survive_idempotent_create(self, sdk):
        """Re-creating same entity (content-hash dedup) must not wipe extra props.

        Object/Subject MERGE by name, so a second create_object with the same
        name matches the existing node.  #452 fixed _create_entity to return
        the canonical id, so the second call's return is usable."""
        first = sdk._create_object("Dedup Object 2", "Object", tag="v1")
        first_id = first.get("id") or first.get("eventId")
        # Second create with same name hits the MERGE'd node; extra props
        # are applied via MATCH + SET, so tag gets updated.
        second = sdk._create_object("Dedup Object 2", "Object", tag="v2")
        # #452: second call must return the canonical id
        assert second["id"] == first_id, "#452: second create must return canonical id"
        fetched = sdk.get_entity(first_id)
        assert fetched.get("tag") == "v2"  # last write wins via _persist_extra_props
        # #452: get_entity with second-returned id also resolves
        fetched2 = sdk.get_entity(second["id"])
        assert fetched2.get("name") == "Dedup Object 2"
        assert fetched2.get("tag") == "v2"

    # ── #452: idempotent create returns canonical id ─────────────────

    def test_idempotent_create_object_returns_canonical_id(self, sdk):
        """#452: second create_object with same name returns canonical (first) id."""
        first = sdk._create_object("Canonical Test", "product")
        second = sdk._create_object("Canonical Test", "product")
        assert second["id"] == first["id"], (
            f"Expected canonical id {first['id']}, got {second['id']}"
        )

    def test_idempotent_create_object_id_resolves_via_get_entity(self, sdk):
        """#452: get_entity on second-returned id returns the node, not {}."""
        first = sdk._create_object("Resolve Test", "product", color="blue")  # noqa: F841
        second = sdk._create_object("Resolve Test", "product", color="red")
        fetched = sdk.get_entity(second["id"])
        assert fetched, f"get_entity({second['id']!r}) returned empty dict"
        assert fetched.get("name") == "Resolve Test"
        assert fetched.get("color") == "red"  # last write wins

    def test_idempotent_create_object_id_works_with_update_entity(self, sdk):
        """#452: update_entity on second-returned id persists props."""
        first = sdk._create_object("Update via second", "product", tag="v1")
        second = sdk._create_object("Update via second", "product", tag="v2")
        updated = sdk.update_knowledge(second["id"], tier="gold")
        assert updated.get("tier") == "gold"
        # verify via canonical id too
        refetch = sdk.get_entity(first["id"])
        assert refetch.get("tier") == "gold"

    def test_idempotent_create_subject_returns_canonical_id(self, sdk):
        """#452: second create_subject with same name returns canonical id."""
        first = sdk._create_subject("alice-subject", "engineer", level="mid")
        second = sdk._create_subject("alice-subject", "engineer", level="senior")
        assert second["id"] == first["id"], (
            f"Expected canonical id {first['id']}, got {second['id']}"
        )
        fetched = sdk.get_entity(second["id"])
        assert fetched.get("name") == "alice-subject"
        assert fetched.get("level") == "senior"  # last write wins

    def test_idempotent_create_subject_with_edges_uses_canonical_id(self, sdk):
        """#452: edge wiring on second create uses canonical node id."""
        owner = sdk._create_subject("owner452", "person")
        first = sdk._create_object("Edge Test 452", "product", ownedBy=owner["id"])
        first_id = first["id"]
        # second create wires edges via canonical id
        second = sdk._create_object("Edge Test 452", "product", managedBy=owner["id"])
        assert second["id"] == first_id
        # verify edge exists (managedBy)
        owned = sdk._get_owned_entities(owner["id"])
        assert any(e.get("id") == first_id for e in owned), (
            "ownedBy edge should connect to canonical node"
        )

    def test_props_none_value_not_stored(self, sdk):
        """None-valued props are skipped (Cypher null sentinel)."""
        obj = sdk._create_object("None Test", "Object", keep="yes", drop=None)
        assert obj.get("keep") == "yes"
        # drop=None must not appear as a node property
        assert "drop" not in obj

    def test_create_source_persists_arbitrary_props(self, sdk):
        # tier is a first-class kwarg (#398): legacy alias 'gold' maps to T0 on
        # credibilityTier; other arbitrary props still persist verbatim.
        src = sdk.register_source(
            "https://example.com/doc", "report",
            tier="gold", team="infra",
        )
        assert src.get("url") == "https://example.com/doc"
        assert src.get("sourceKind") == "report"
        assert src.get("team") == "infra"
        assert src.get("credibilityTier") == "T0"  # alias mapped (dual-write)

    def test_meta_keys_not_stored_as_props(self, sdk):
        """Control keys (edge-wired / structural) never leak as node props."""
        alice = sdk._create_subject("alice", "person")["id"]
        team = sdk._create_subject("team-x", "team")["id"]
        pm = sdk._create_subject("pm", "person")["id"]
        obj = sdk._create_object(
            "Control Test", "product",
            authoredBy=alice, ownedBy=team, managedBy=pm,
        )
        assert obj["id"]
        assert "authoredBy" not in obj
        assert "ownedBy" not in obj
        assert "managedBy" not in obj
        assert "type" not in obj


# ── from_uri scheme normalization ─────────────────────────────────────

class TestUriSchemes:
    def test_supported_schemes(self):
        assert set(_SUPPORTED_URI_SCHEMES) >= {"docker", "redis", "rediss"}

    def test_docker_redis_rediss_accepted(self):
        for scheme in ("docker", "redis", "rediss"):
            assert _validate_uri_scheme(scheme) == scheme

    def test_unsupported_scheme_rejected(self):
        with pytest.raises(ValueError, match="Unsupported scheme: postgresql"):
            _validate_uri_scheme("postgresql")

    def test_cloud_uri_parses_like_docker(self):
        """A redis:// cloud URI carries the same parse shape as docker://."""
        from urllib.parse import urlparse
        uri = "redis://default:secret@db.example.falkordb.cloud:6379/tortoise"
        parsed = urlparse(uri)
        _validate_uri_scheme(parsed.scheme)
        assert parsed.hostname == "db.example.falkordb.cloud"
        assert parsed.port == 6379
        assert parsed.password == "secret"
        assert parsed.path == "/tortoise"


# ── from_uri arg forwarding (regression: #13428c7 username drop, rediss TLS) ──

class TestFromUriForwarding:
    def test_from_uri_forwards_rediss_tls_and_credentials(self, monkeypatch):
        """rediss:// must forward ssl=True + username/password/host/port/graph.

        Regression guard for the historical P0 where from_uri parsed the
        username but never passed it to the FalkorDB constructor (#13428c7).
        """
        captured = {}
        from tortoise.projection import FalkorProjection

        def fake_init(self, *args, **kwargs):
            captured.update(kwargs)

        monkeypatch.setattr(FalkorProjection, "__init__", fake_init)
        # TEST-PREFIXED path: `from_uri` journals its resolved graph name in a
        # test session, and the session-end sweep drops every journaled graph
        # except the env-URI default — a shared path would put the dev/compose
        # graph in that drop set (#7795). The census in test_derived_names.py
        # takes its literal-test-prefix branch, so no route-table exemption is
        # needed here.
        FalkorProjection.from_uri(
            "rediss://myuser:mypass@db.example.com:6379/test_sdk_props_coercion"
        )
        assert captured["username"] == "myuser"
        assert captured["password"] == "mypass"
        assert captured["host"] == "db.example.com"
        assert captured["port"] == 6379
        assert captured["graph_name"] == "test_sdk_props_coercion"
        assert captured["ssl"] is True

    def test_from_uri_docker_no_ssl(self, monkeypatch):
        captured = {}
        from tortoise.projection import FalkorProjection

        def fake_init(self, *args, **kwargs):
            captured.update(kwargs)

        monkeypatch.setattr(FalkorProjection, "__init__", fake_init)
        FalkorProjection.from_uri(
            "docker://:@localhost:16379/test_sdk_props_coercion"
        )
        assert captured["ssl"] is False
        assert captured["graph_name"] == "test_sdk_props_coercion"


# ── _load_dotenv parsing (inline comments, quoted values, bare #) ────────

class TestLoadDotenv:
    def test_strips_inline_comments_and_preserves_bare_hash(self, monkeypatch, tmp_path):
        from tortoise.mcp_server import _load_dotenv
        env = tmp_path / ".env"
        env.write_text(
            'PLAIN=value # inline comment\n'
            'PASSWORD=a#b\n'
            'QUOTED="quoted value"\n'
            'EXPORTED=export me\n'
        )
        for k in ("PLAIN", "PASSWORD", "QUOTED", "EXPORTED"):
            monkeypatch.delenv(k, raising=False)
        _load_dotenv(str(env))
        assert os.environ.get("PLAIN") == "value"
        assert os.environ.get("PASSWORD") == "a#b"  # bare # in value preserved
        assert os.environ.get("QUOTED") == "quoted value"
        assert os.environ.get("EXPORTED") == "export me"

    def test_does_not_override_existing_env(self, monkeypatch, tmp_path):
        from tortoise.mcp_server import _load_dotenv
        env = tmp_path / ".env"
        env.write_text("EXISTING=from-dotenv\n")
        monkeypatch.setenv("EXISTING", "from-env")
        _load_dotenv(str(env))
        assert os.environ.get("EXISTING") == "from-env"

    def test_missing_file_is_noop(self, monkeypatch, tmp_path):
        from tortoise.mcp_server import _load_dotenv
        _load_dotenv(str(tmp_path / "does-not-exist.env"))  # must not raise

    def test_quoted_value_with_space_hash_preserved(self, monkeypatch, tmp_path):
        from tortoise.mcp_server import _load_dotenv
        env = tmp_path / ".env"
        env.write_text('QUOTED_HASH="a # b"\n')
        monkeypatch.delenv("QUOTED_HASH", raising=False)
        _load_dotenv(str(env))
        assert os.environ.get("QUOTED_HASH") == "a # b"

    def test_does_not_override_explicit_empty_env(self, monkeypatch, tmp_path):
        from tortoise.mcp_server import _load_dotenv
        env = tmp_path / ".env"
        env.write_text("EMPTY_OVERRIDE=from-dotenv\n")
        monkeypatch.setenv("EMPTY_OVERRIDE", "")  # explicitly set empty
        _load_dotenv(str(env))
        assert os.environ.get("EMPTY_OVERRIDE") == ""  # .env must NOT win


# ── Regression: import-time no-connect (#451) ────────────────────────

class TestNoConnectAtImport:
    """Importing tortoise.mcp_server must NOT construct TortoiseSDK.

    Regression for #451: the module used to call TortoiseSDK() + 3x
    Docker retry + sys.exit(1) at import time, breaking any environment
    without a live FalkorDB server (CI, TestLoadDotenv, clean checkout).
    """

    def test_import_does_not_construct_tortoisesdk(self, monkeypatch):
        """Monkeypatch TortoiseSDK, import mcp_server fresh, assert no call."""
        import importlib  # noqa: F401, I001
        import tortoise.sdk

        called = False
        real_init = tortoise.sdk.TortoiseSDK.__init__

        def fake_init(self, *args, **kwargs):
            nonlocal called
            called = True
            return real_init(self, *args, **kwargs)

        # Patch TortoiseSDK.__init__ globally — _get_sdk() calls
        # TortoiseSDK() which routes through this class.
        monkeypatch.setattr(tortoise.sdk.TortoiseSDK, "__init__", fake_init)

        # Remove mcp_server from module cache to force fresh import
        sys.modules.pop("tortoise.mcp_server", None)

        try:
            import tortoise.mcp_server as fresh  # noqa: F811, RUF100
            # #6136: attribute the claim to THIS import. `called` below is a
            # PROCESS-GLOBAL negative — under xdist a co-tenant module's leaked
            # thread or cached side effect in the same worker trips it with no
            # relation to this import, which is why the CI red was
            # unreproducible (measured: `1 failed, 1744 passed` on gw1 while
            # this test passes serially, under `-n 2`, and as a whole module).
            # The #451 invariant is about the IMPORT, so assert it on the
            # freshly imported module itself: `_sdk` is the cache `_get_sdk()`
            # populates, so it being None is exactly "this import built no
            # SDK", with no attribution to another caller.
            assert fresh._sdk is None and fresh.sdk is None, (
                "tortoise.mcp_server must NOT construct a TortoiseSDK at "
                "import time — construction is deferred to _get_sdk() on "
                "first use (#451). "
                f"_sdk={fresh._sdk!r}, sdk={fresh.sdk!r}"
            )
            # The global counter stays as a diagnostic ONLY: it can no longer
            # fail this test, but if it fires while `_sdk` is None above, the
            # construction came from elsewhere in this process — print it so
            # the distinction is visible instead of being an unattributable
            # red.
            if called:
                print(
                    "[#451] note: an SDK was constructed elsewhere in this "
                    "process during the import window; mcp_server's own "
                    "_sdk is still None, so this import is clean."
                )
        finally:
            tortoise.sdk.TortoiseSDK.__init__ = real_init

    def test_import_preserves_module_api(self):
        """After import: sdk is None; _get_sdk, tools, _load_dotenv present."""
        import tortoise.mcp_server as mcp_mod
        assert mcp_mod.sdk is None, "sdk must be None at import time (#451)"
        assert callable(mcp_mod._get_sdk), "_get_sdk must be callable"
        assert callable(mcp_mod._load_dotenv), "_load_dotenv must be callable"
        assert callable(mcp_mod.tortoise_create_point), "core tool must be importable"
