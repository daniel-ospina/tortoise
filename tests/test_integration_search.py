"""Integration tests for #7849 — pack-aware search, chain verification, migration, and MCP surface.

Requires live FalkorDB. Skips gracefully when unavailable.

Usage:
    TORTOISE_DB_URI=docker://localhost:6379/tortoise_test_integration_search pytest tests/test_integration_search.py -v
    pytest tests/test_integration_search.py -v -m integration  # (with marker config)
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# ── FalkorDB availability check ────────────────────────────────────────────
# Try env URI, then common local defaults (docker://localhost:6379, :16379)
import os as _os

from tests import _live_utils

FALKORDB_AVAILABLE = False
_uri_candidates = [
    _os.environ.get("TORTOISE_DB_URI"),
    _live_utils.docker_uri(
        "tortoise_test_integration_search", password=None),
    _live_utils.legacy_uri(
        "tortoise_test_integration_search", password=None),
]
_old_uri = _os.environ.get("TORTOISE_DB_URI")

try:
    for _uri in _uri_candidates:
        if not _uri:
            continue
        # ⛔ ⛔ A rename or typo in a seam this probe touches must NOT be read as
        #   "storage unavailable": that is exactly how #13899's retirement hid for a
        #   whole wave — the probe's own `except Exception` turned an AttributeError
        #   into a SKIP locally and a hard refusal in CI that names no retired door
        #   (#14114 class 2, #14125). `AttributeError`/`NameError`/`TypeError`/`ImportError` are
        #   PROGRAMMING errors and are re-raised; only genuine transport/driver
        #   failures fall through to the unavailable arm.
        try:
            from tortoise.sdk import TortoiseSDK
            # URI comes from TORTOISE_DB_URI env var, not positional arg.
            # R3 (#221): probe with the candidate URI, then ALWAYS restore the
            # original value (try/finally) — never leak a fixed graph name
            # into the session. Per-test isolation comes from the conftest
            # autouse fixture, not from this module-level probe.
            _os.environ["TORTOISE_DB_URI"] = _uri
            _sdk = TortoiseSDK()
            try:
                _sdk.graph_overview("status")
                FALKORDB_AVAILABLE = True
            finally:
                _sdk.close()
            break
        except (AttributeError, NameError, TypeError, ImportError):
            raise
        except Exception:
            # Try next candidate.
            continue
finally:
    # R3 (#221): ALWAYS restore the original env (success or failure) so the
    # session's conftest URI is intact and no fixed graph name leaks.
    if _old_uri is None:
        _os.environ.pop("TORTOISE_DB_URI", None)
    else:
        _os.environ["TORTOISE_DB_URI"] = _old_uri


# ── Helpers ─────────────────────────────────────────────────────────────────

def _cleanup_sdk(sdk, *point_ids: str):
    """Delete test points by ID. Best-effort — logs cleanup failures."""
    import logging
    _log = logging.getLogger(__name__)
    for pid in point_ids:
        try:
            sdk._delete_point(pid)
        except Exception as e:
            _log.warning("Cleanup failed for point %s: %s", pid, e)


def _create_test_points(sdk):
    """Create a small graph of inter-related points for chain-verification tests.

    Returns (ids_dict, operator_ids) where ids_dict has keys:
        jtbd, uc, uj, wf, req, feature, customer_seg
    """
    jtbd = sdk._create_point(
        "product-strategy:jobToBeDone", "Deliver product insights", jtbd_id="JTBD-7849-1",
    )
    uc = sdk._create_point(
        "product-strategy:useCase", "Analyze market trends", uc_id="UC-7849-1",
    )
    uj = sdk._create_point(
        "product-strategy:userJourney", "Market analyst workflow", covered_use_cases="UC-7849-1",
    )
    wf = sdk._create_point(
        "product-strategy:workflow", "Weekly analysis pipeline", enables_jtbd="JTBD-7849-1",
    )
    # #7848: `dev:requirement` is no longer a DECLARED kind (requirement is an
    # Object kind declared by product-strategy; the old spelling survives only
    # as a read alias for stored Points); use a still-point dev kind here.
    req = sdk._create_point(
        "dev:technicalDebt", "REQ-1: Data pipeline", enabled_workflow=wf["id"],
    )
    feature = sdk._create_point(
        "product-strategy:feature", "Automated reporting", )
    customer_seg = sdk._create_point(
        "product-strategy:customerSegment", "Enterprise data teams", )

    # Build relationships:
    # JTBD -(composedOf)-> UC
    op_composed = sdk._create_operator(
        "composedOf", jtbd["id"], [uc["id"]],
    )
    # Feature -(addresses)-> CustomerSegment
    op_addresses = sdk._create_operator(
        "IMPL", feature["id"], [customer_seg["id"]], label="addresses",
    )

    ids = {
        "jtbd": jtbd["id"],
        "uc": uc["id"],
        "uj": uj["id"],
        "wf": wf["id"],
        "req": req["id"],
        "feature": feature["id"],
        "customer_seg": customer_seg["id"],
    }
    operator_ids = [op_composed["id"], op_addresses["id"]]
    return ids, operator_ids


# ── Cross-entity search (#7849) ────────────────────────────────────────────


@pytest.fixture
def mcp_transport(monkeypatch):
    """Initialize the MCP transport mode so _safe()'s auth gate passes.

    Without this, _safe() returns the fail-closed "MCP transport mode not
    initialized" error before any validation runs — the entity_type
    validation tests would assert against the auth error, not the real one.
    Stdio mode with no TORTOISE_API_KEY = local dev mode (the CI/live-FalkorDB
    default), which is what these tests exercise.
    """
    from tortoise import mcp_server
    from tortoise.mcp_auth import _transport_mode

    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    # Keep the MCP reader on the same live URI as this test's independent
    # writer even if another fixture initialized the process-wide SDK.
    reader = TortoiseSDK()
    monkeypatch.setattr(mcp_server, "sdk", reader)
    token = _transport_mode.set("stdio")
    try:
        yield
    finally:
        _transport_mode.reset(token)
        reader.close()


@pytest.mark.skipif(not FALKORDB_AVAILABLE, reason="FalkorDB not available")
@pytest.mark.usefixtures("mcp_transport")
class TestCrossEntitySearch:
    """Test tortoise_search with entity_type='event' and 'subject'."""

    def test_search_events_returns_list(self):
        """tortoise_search with entity_type='event' returns list."""
        from tortoise.mcp_server import tortoise_search
        result = tortoise_search("test", entity_type="event", limit=5)
        assert isinstance(result["results"], list), result

    def test_search_subjects_returns_list(self):
        """tortoise_search with entity_type='subject' returns list."""
        from tortoise.mcp_server import tortoise_search
        result = tortoise_search("test", entity_type="subject", limit=5)
        assert isinstance(result["results"], list), result

    def test_search_event_has_expected_fields(self):
        """Event search results include eventId and eventKind when available."""
        from tortoise.mcp_server import tortoise_search
        result = tortoise_search(entity_type="event", limit=5)
        for entry in result["results"]:
            # Event results come from the batch query — check they have sensible shape
            assert isinstance(entry, dict)
            assert "id" in entry or "error" in entry

    def test_search_subject_has_expected_fields(self):
        """Subject search results include subjectKind when available."""
        from tortoise.mcp_server import tortoise_search
        result = tortoise_search(entity_type="subject", limit=5)
        for entry in result["results"]:
            assert isinstance(entry, dict)
            assert "id" in entry or "error" in entry

    def test_search_point_is_default(self):
        """Omitting entity_type defaults to 'point'."""
        from tortoise.mcp_server import tortoise_search
        result = tortoise_search("test", limit=5)
        assert isinstance(result["results"], list), result

    def test_entity_type_validation(self):
        """Invalid entity_type raises ValueError."""
        from tortoise.mcp_server import tortoise_search
        result = tortoise_search("test", entity_type="invalid-type", limit=5)
        if isinstance(result, dict) and "error" in result:
            assert "entity_type" in str(result["error"]).lower()


# ── Chain verification with packs loaded (#7849) ───────────────────────────

@pytest.mark.skipif(not FALKORDB_AVAILABLE, reason="FalkorDB not available")
class TestChainVerificationWithPacks:
    """Test check_structure resolves product-strategy:useCase and related kinds."""

    def test_check_structure_runs_with_packs(self):
        """check_structure returns a list (may be empty or contain violations)."""
        sdk = TortoiseSDK()
        try:
            result = sdk._check_structure()
            assert isinstance(result, list)
        finally:
            del sdk

    def test_check_structure_resolves_product_strategy_use_case(self):
        """Verify that check_structure uses pack-aware _expand_kind for useCase."""
        sdk = TortoiseSDK()
        ids = {}
        operator_ids = []
        try:
            ids, operator_ids = _create_test_points(sdk)

            # Run check_structure — should resolve product-strategy:useCase via
            # pack expansion (not just bare 'useCase'). verify the kinds are found.
            violations = sdk._check_structure()
            assert isinstance(violations, list)

            # Key assertion: check_structure ran against pack-prefixed kinds and
            # found our test points (they appear in violations OR are clean).
            # The composedOf-wired useCase (jtbd→uc) should NOT be an orphan_use_case.
            uc_violations = [v for v in violations if v.get("id") == ids["uc"]]
            uc_types = {v["type"] for v in uc_violations}
            assert "orphan_use_case" not in uc_types, (
                f"useCase should have parent JTBD (composedOf wired), got: {uc_types}"
            )
        finally:
            _cleanup_sdk(sdk, *ids.values())
            for oid in operator_ids:
                try:  # noqa: SIM105
                    sdk._delete_point(oid)
                except Exception:
                    pass
            del sdk

    def test_check_structure_detects_orphan_use_case(self):
        """An orphan useCase (no parent JTBD) should be detected."""
        sdk = TortoiseSDK()
        created = []
        try:
            # Create a useCase with a composedOf operator but NO parent JTBD (orphan).
            # The operator gives it edges so check_structure flags orphan_use_case,
            # not orphaned_draft (which fires for draft points with zero edges).
            orphan = sdk._create_point(
                "product-strategy:useCase", "Orphan use case", uc_id="UC-ORPHAN-7849",
            )
            created.append(orphan["id"])
            op = sdk._create_operator("composedOf", orphan["id"], [orphan["id"]])
            created.append(op["id"])

            violations = sdk._check_structure()
            our_violations = [v for v in violations if v.get("id") == orphan["id"]]
            assert len(our_violations) >= 1, (
                f"Expected orphan useCase violation for {orphan['id']}, got none"
            )
            types = {v["type"] for v in our_violations}
            assert "orphan_use_case" in types, (
                f"Expected orphan_use_case in {types}"
            )
        finally:
            _cleanup_sdk(sdk, *created)
            del sdk

    def test_check_structure_detects_dangling_use_case_ref(self):
        """A userJourney referencing a non-existent UC should be detected."""
        sdk = TortoiseSDK()
        created = []
        try:
            # Create a userJourney with a dangling UC reference.
            # Add an operator so it has edges (otherwise flagged orphaned_draft).
            uj = sdk._create_point(
                "product-strategy:userJourney", "Dangling ref journey", covered_use_cases="UC-NONEXISTENT-7849",
            )
            created.append(uj["id"])
            op = sdk._create_operator("composedOf", uj["id"], [uj["id"]])
            created.append(op["id"])

            violations = sdk._check_structure()
            our_violations = [v for v in violations if v.get("id") == uj["id"]]
            types = {v["type"] for v in our_violations}
            assert "dangling_use_case_ref" in types, (
                f"Expected dangling_use_case_ref in {types}"
            )
        finally:
            _cleanup_sdk(sdk, *created)
            del sdk

    def test_check_structure_returns_violations_as_dicts(self):
        """All violations are dicts with expected keys."""
        sdk = TortoiseSDK()
        try:
            violations = sdk._check_structure()
            for v in violations:
                assert isinstance(v, dict)
                assert "type" in v
                assert "message" in v
        finally:
            del sdk


# ── Migration script (#7849) ───────────────────────────────────────────────

@pytest.mark.skipif(not FALKORDB_AVAILABLE, reason="FalkorDB not available")
class TestMigrationScript:
    """Test migrate_kinds updates old core kinds to pack-prefixed."""

    def test_migrate_returns_dict(self):
        """migrate() returns {old_kind: count_updated}. May be empty."""
        from tortoise.migrate_kinds import migrate
        sdk = TortoiseSDK()
        try:
            result = migrate(sdk)
            assert isinstance(result, dict)
        finally:
            del sdk

    def test_migrate_updates_old_kind(self):
        """An OBJECT carrying the flat kind is re-typed to the pack spelling.

        #15147: this row asserted the POINT spelling until the P0 was fixed.
        The four `product-strategy` option/state kinds are objectKinds, so the
        migration row re-types `:Object {objectKind:'useCase'}` — a `:Point`
        spelling assert would pin the retired shape the migration must no
        longer be able to produce. `test_migration_cannot_retype_a_promoted_kind
        _as_a_point` is the other half.
        """
        from tortoise.migrate_kinds import migrate
        sdk = TortoiseSDK()
        created = None
        try:
            # Create an OBJECT with an old core kind
            obj = sdk._create_object("Migration test use case",
                                     objectKind="useCase")
            created = obj["id"]

            # Before migration, it should have old kind
            fetched = sdk._get_entity(created)
            assert fetched.get("objectKind") == "useCase"

            # Run migration
            result = migrate(sdk)
            assert isinstance(result, dict)
            assert result.get("useCase", {}).get("count", 0) >= 1

            # After migration, kind should be updated
            fetched = sdk._get_entity(created)
            assert fetched.get("objectKind") == "product-strategy:useCase"
        finally:
            if created:
                sdk._delete_entity(created)
            del sdk

    def test_migration_cannot_retype_a_promoted_kind_as_a_point(self):
        """#15147 P0: the migration must never write a retired POINT spelling.

        ⛔ THIS IS THE MEASURED DEFECT, not a hypothetical. Until #15147 the four
        rows carried the third element `"point"`, and `_do_migrate` turns that
        into a LABEL via `ENTITY_LABELS` — so the script emitted raw Cypher
        re-typing rows INTO `:Point {pointKind: 'product-strategy:useCase'}`, the
        exact spelling #15150 retired (`_POINT_KINDS_REMOVED` refuses NEW writes
        of it) while no door screens this writer. A green assertion on that
        output was pinning the defect.

        Two claims, both about the MODEL, not about this run's counters:
          1. a legacy `:Point {pointKind:'useCase'}` is NOT re-typed — precedent
             #7848 (`requirement`): a legacy point is not relocated and stays in
             the graph. ⛔ It is NOT reached through
             `pack_registry.LEGACY_KIND_ALIASES` (that dict holds `requirement`,
             `product-strategy:requirement` and `deployment`, none of the four
             kinds here); it is reached only by the BARE spelling, because
             `bare_inherits` is one-directional — `read_filter_kinds('useCase')`
             returns both spellings while
             `read_filter_kinds('product-strategy:useCase')` returns itself
             alone. #2786 owns whether that gap is repaired;
          2. after a migration, NO `:Point` in the graph carries one of the four
             pack spellings.
        """
        from tortoise.migrate_kinds import MIGRATIONS, migrate
        sdk = TortoiseSDK()
        point_id = None
        try:
            promoted = {
                "useCase", "jobToBeDone", "userJourney", "valueProposition",
            }
            # (0) the rows themselves: none of the four is on the POINT arm.
            for old_kind, new_kind, entity_type in MIGRATIONS:
                if new_kind.split(":", 1)[-1] in promoted:
                    assert entity_type != "point", (
                        f"{old_kind!r} is re-typed as a POINT ({new_kind!r}); "
                        "the pack declares these four as objectKinds")

            # (1) a legacy Point is left alone (`_create_point` only WARNS on an
            # unrecognized kind today, so an old graph's row is reproducible).
            point_id = sdk._create_point("useCase", "Legacy point spelling")["id"]
            migrate(sdk)
            fetched = sdk._get_point(point_id)
            assert fetched.get("pointKind") == "useCase", (
                "a legacy :Point was re-typed — a kind-property SET cannot "
                "relocate a node, and #7848's precedent is to leave it (it "
                "stays readable through the BARE spelling only, and #2786 owns "
                f"that gap; got {fetched.get('pointKind')!r})")

            # (2) no Point anywhere carries the retired spelling.
            rows = sdk._get_proj().g.ro_query(
                "MATCH (n:Point) WHERE n.pointKind IN $kinds "
                "RETURN n.pointKind LIMIT 5",
                params={"kinds": [f"product-strategy:{k}" for k in promoted]},
            ).result_set
            assert rows == [], f"migration produced retired point spellings: {rows}"
        finally:
            if point_id:
                _cleanup_sdk(sdk, point_id)
            del sdk

    def test_a_legacy_promoted_point_is_visible_only_through_the_bare_spelling(self):
        """#15173 review F1: the corrected `migrate_kinds` sentence is GRADED here.

        `migrate_kinds` told a reader that a legacy `:Point {pointKind:'useCase'}`
        "is read through the legacy alias (`LEGACY_KIND_ALIASES`)". That is
        FALSE — the dict holds `requirement`, `product-strategy:requirement` and
        `deployment` only — and the mechanism that does reach the row is
        NARROWER than the alias claim implies: `bare_inherits` is
        one-directional, so the bare spelling reaches the namespaced rows while
        a read keyed on `product-strategy:useCase` never reaches a stored bare
        `pointKind`. Pinned so a pack change that widens or narrows that
        visibility reds HERE rather than silently falsifying a comment a future
        reader trusts (#2786 owns whether the gap should be repaired).

        No graph is touched: this is a registry fact, and it is the fact the
        comment now states.
        """
        from tortoise.pack_registry import LEGACY_KIND_ALIASES, PackRegistry

        promoted = {"useCase", "jobToBeDone", "userJourney", "valueProposition"}
        aliased = set(LEGACY_KIND_ALIASES) | {
            old for olds in LEGACY_KIND_ALIASES.values() for old in olds}
        assert promoted.isdisjoint(aliased), (
            "a promoted kind now IS in LEGACY_KIND_ALIASES, so the F1 correction "
            "in `tortoise/migrate_kinds.py` (which states it is not) is stale — "
            f"re-read it: {sorted(promoted & aliased)}")

        registry = PackRegistry(Path(__file__).resolve().parents[1] / "packs")
        registry.load_all()
        for kind in sorted(promoted):
            namespaced = f"product-strategy:{kind}"
            bare_reads = set(registry.read_filter_kinds(kind))
            pack_reads = set(registry.read_filter_kinds(namespaced))
            assert bare_reads == {kind, namespaced}, (
                f"the BARE spelling `{kind}` no longer reaches both spellings "
                f"({sorted(bare_reads)}) — the `migrate_kinds` comment says a "
                "legacy point stays readable through it")
            assert pack_reads == {namespaced}, (
                f"a read keyed on `{namespaced}` now reaches "
                f"{sorted(pack_reads - {namespaced})}, i.e. `bare_inherits` is no "
                "longer one-directional — the `migrate_kinds` comment's F1 "
                "correction (and #2786's framing) must be re-read")

    def test_migrate_is_idempotent(self):
        """Running migrate twice on already-migrated objects produces 0 updates."""
        from tortoise.migrate_kinds import migrate
        sdk = TortoiseSDK()
        created = None
        try:
            obj = sdk._create_object("Idempotent test", objectKind="jobToBeDone")
            created = obj["id"]
            # First run
            first = migrate(sdk)
            assert first.get("jobToBeDone", {}).get("count", 0) >= 1

            # Second run — should find 0 objects with old kind
            second = migrate(sdk)
            assert second.get("jobToBeDone", {}).get("count", 0) == 0
        finally:
            if created:
                sdk._delete_entity(created)
            del sdk

    def test_migration_never_writes_a_promoted_kind_as_a_point(self):
        """#15157: the four #15147 kinds must not be re-typed as POINT kinds.

        ⛔ THE MEASURED DEFECT, not a hypothetical: until this fix the four rows
        carried the third element `"point"`, and `_do_migrate` turns that into a
        LABEL via `ENTITY_LABELS` — so the script emitted raw Cypher re-typing
        nodes INTO `:Point {pointKind: 'product-strategy:useCase'}`, a spelling
        the model declares only as an objectKind (`known_kinds('pointKind')`
        dropped it in `_POINT_KINDS_REMOVED`) and which the hosted
        `CreatePointRequest.valid_kind` refuses. No door screens this writer
        (#9068), so the migration was the one writer that could still
        manufacture it.

        Three claims, all about the MODEL rather than this run's counters:
          1. none of the four rows is on the POINT arm;
          2. a legacy `:Point {pointKind:'useCase'}` is NOT re-typed — precedent
             #7848 (`requirement`): a kind-property SET cannot relocate a node,
             so it stays, readable through the BARE spelling only
             (`read_filter_kinds('useCase')` carries the namespaced form; the
             namespaced spelling does not expand back — #6146);
          3. the migration ADDS no `:Point` carrying one of the four pack
             spellings — measured on NODE IDENTITY, not on the set of spellings:
             a spelling that already exists elsewhere in a session-shared graph
             contributes nothing to a set difference, so a spelling-set comparison
             would pass while the population grew.
        """
        from tortoise.migrate_kinds import MIGRATIONS, migrate
        sdk = TortoiseSDK()
        point_id = None
        try:
            promoted = {
                "useCase", "jobToBeDone", "userJourney", "valueProposition",
            }
            for old_kind, new_kind, entity_type in MIGRATIONS:
                if new_kind.split(":", 1)[-1] in promoted:
                    assert entity_type == "object", (
                        f"{old_kind!r} is re-typed as a {entity_type!r}; the pack "
                        "declares these four as objectKinds")

            def retired_point_nodes(_sdk) -> set[str]:
                """The `:Point` NODES storing a pack spelling right now.

                ⛔ Two scoping decisions, both measured:
                * GLOBAL scans are wrong: the graph is SESSION-shared, so "no
                  `:Point` carries a pack spelling" reds on a row an earlier test
                  (or an older release's migration) left behind and blames THIS
                  run for it. Hence a before/after difference.
                * And the difference must be over NODE IDENTITY, not over the set
                  of spellings: a spelling that already exists anywhere in the
                  graph contributes nothing to a set-of-strings difference, so
                  that form passes while the population it is about grows.
                """
                rows = _sdk._get_proj().g.ro_query(
                    "MATCH (n:Point) WHERE n.pointKind IN $kinds "
                    "RETURN n.id",
                    params={"kinds": [f"product-strategy:{k}" for k in promoted]},
                ).result_set
                return {row[0] for row in rows}

            before = retired_point_nodes(sdk)

            # A legacy point (`_create_point` WARNS on an unrecognized kind, so
            # an old graph's row is reproducible here).
            point_id = sdk._create_point("useCase", "Legacy point spelling")["id"]
            migrate(sdk)

            fetched = sdk._get_point(point_id)
            assert fetched.get("pointKind") == "useCase", (
                "a legacy :Point was re-typed as a pack spelling — a kind-property "
                "SET cannot relocate a node, and #7848's precedent is to leave it "
                f"(got {fetched.get('pointKind')!r})")

            produced = retired_point_nodes(sdk) - before
            assert produced == set(), (
                "the migration gave a retired point spelling to :Point node(s) "
                f"{sorted(produced)}")
        finally:
            if point_id:
                _cleanup_sdk(sdk, point_id)
            del sdk

    def test_the_point_arm_still_migrates_a_declared_point_kind(self):
        """A declared point kind (`technicalDebt`) is still re-typed end to end.

        Review cycle 2 (P3): retargeting the four S11 rows moved BOTH positive
        migrate tests to the object arm, leaving no end-to-end coverage of the
        point arm at all. `technicalDebt` is the row that keeps it: its target
        `dev:technicalDebt` is a spelling `read_filter_kinds('technicalDebt')`
        returns, so the migration leaves the row findable by its own kind
        (measured — the surviving `workflow` row does NOT have that property;
        see #15316).
        """
        from tortoise.migrate_kinds import migrate
        from tortoise.pack_registry import PackRegistry, default_packs_dir
        sdk = TortoiseSDK()
        created = None
        try:
            target = "dev:technicalDebt"
            reg = PackRegistry(default_packs_dir())
            reg.load_all()
            assert target in reg.read_filter_kinds("technicalDebt"), (
                "the migration target must stay reachable by the kind it re-types")

            created = sdk._create_point("technicalDebt", "Declared point arm")["id"]
            migrate(sdk)

            fetched = sdk._get_point(created)
            assert fetched.get("pointKind") == target
        finally:
            if created:
                _cleanup_sdk(sdk, created)
            del sdk

    def test_migrate_all_mapped_kinds(self):
        """All entries in MIGRATIONS are valid (old, new, entity_type) tuples."""
        from tortoise.migrate_kinds import MIGRATIONS
        assert isinstance(MIGRATIONS, list)
        assert len(MIGRATIONS) > 0
        for entry in MIGRATIONS:
            assert len(entry) == 3, f"Expected (old, new, entity_type), got: {entry}"
            old, new, entity_type = entry  # noqa: RUF059
            assert ":" in new, f"{new} must be pack-prefixed"
            ns, kind = new.split(":", 1)
            assert ns, f"namespace missing in {new}"
            assert kind, f"kind missing in {new}"


# ── MCP tool surface (#7849) ───────────────────────────────────────────────

@pytest.mark.skipif(not FALKORDB_AVAILABLE, reason="FalkorDB not available")
@pytest.mark.usefixtures("mcp_transport")
class TestMCPSurface:
    """Test tortoise_search with relationship_filter and traversal_path."""

    @pytest.mark.parametrize("stale_reader", [False, True], ids=["fresh", "cached-other-graph"])
    def test_relationship_filter_format(self, request, monkeypatch, stale_reader):
        """relationship_filter with 'predicate:target_id' format."""
        from tortoise import mcp_server
        from tortoise.mcp_server import tortoise_search

        if stale_reader:
            # A previous fixture left a lazy reader bound to its own graph (#17832).
            previous = TortoiseSDK(graph_name="test_" + _os.urandom(8).hex())
            monkeypatch.setattr(mcp_server, "_sdk", previous)
            request.addfinalizer(previous.close)

        sdk_obj = TortoiseSDK()
        ids = {}
        op_ids = []
        try:
            ids, op_ids = _create_test_points(sdk_obj)

            # Search for features connected to our customer segment via 'addresses'
            result = tortoise_search(
                kind="product-strategy:feature",
                relationship_filter=f"addresses:{ids['customer_seg']}",
                limit=10,
            )
            assert isinstance(result["results"], list), result
            found_ids = {r["id"] for r in result["results"]}
            assert ids["feature"] in found_ids, found_ids
            unrelated = tortoise_search(
                kind="product-strategy:feature",
                relationship_filter=f"addresses:{ids['jtbd']}",
                limit=10,
            )
            assert unrelated["results"] == [], unrelated
        finally:
            _cleanup_sdk(sdk_obj, *ids.values())
            for oid in op_ids:
                try:  # noqa: SIM105
                    sdk_obj._delete_point(oid)
                except Exception:
                    pass
            del sdk_obj

    def test_relationship_filter_invalid_format_warns(self):
        """Malformed relationship_filter returns empty or error."""
        from tortoise.mcp_server import tortoise_search

        result = tortoise_search(
            "test",
            relationship_filter="no-colon-here",
            limit=5,
        )
        # Should not crash — returns list or error dict
        assert isinstance(result, (list, dict))

    def test_traversal_path_resolves(self):
        """traversal_path 'Product→Feature' resolves via pack registry."""
        from tortoise.mcp_server import tortoise_search

        sdk_obj = TortoiseSDK()
        ids = {}
        op_ids = []
        try:
            ids, op_ids = _create_test_points(sdk_obj)

            # 'Product→Feature' should resolve to predicate='contains' via
            # product-strategy pack's relations
            result = tortoise_search(
                traversal_path="Product→Feature",
                limit=10,
            )
            assert isinstance(result["results"], list), result
        finally:
            _cleanup_sdk(sdk_obj, *ids.values())
            for oid in op_ids:
                try:  # noqa: SIM105
                    sdk_obj._delete_point(oid)
                except Exception:
                    pass
            del sdk_obj

    def test_traversal_path_feature_to_segment(self):
        """traversal_path 'Feature→CustomerSegment' resolves 'addresses' predicate."""
        from tortoise.mcp_server import tortoise_search

        sdk_obj = TortoiseSDK()
        ids = {}
        op_ids = []
        try:
            ids, op_ids = _create_test_points(sdk_obj)

            # 'Feature→CustomerSegment' should resolve to predicate='addresses'
            result = tortoise_search(
                traversal_path="Feature→CustomerSegment",
                limit=10,
            )
            assert isinstance(result["results"], list), result
        finally:
            _cleanup_sdk(sdk_obj, *ids.values())
            for oid in op_ids:
                try:  # noqa: SIM105
                    sdk_obj._delete_point(oid)
                except Exception:
                    pass
            del sdk_obj

    def test_traversal_path_unknown_returns_empty(self):
        """Unknown traversal_path returns empty list gracefully."""
        from tortoise.mcp_server import tortoise_search

        result = tortoise_search(
            "test",
            traversal_path="Unknown→Nonsense",
            limit=5,
        )
        assert isinstance(result, (list, dict))

    def test_traversal_path_ascii_warns(self):
        """ASCII '->' triggers warning but doesn't crash."""
        from tortoise.mcp_server import tortoise_search

        result = tortoise_search(
            "test",
            traversal_path="Product->Feature",
            limit=5,
        )
        assert isinstance(result, (list, dict))

    def test_combined_filters(self):
        """relationship_filter + traversal_path + kind expansion together."""
        from tortoise.mcp_server import tortoise_search

        sdk_obj = TortoiseSDK()
        ids = {}
        op_ids = []
        try:
            ids, op_ids = _create_test_points(sdk_obj)

            # Combine kind expansion (WorkItem → dev:issue, pm:issue, etc.)
            # with traversal_path filter
            result = tortoise_search(
                kind="WorkItem",
                traversal_path="Feature→CustomerSegment",
                limit=10,
            )
            assert isinstance(result["results"], list), result
        finally:
            _cleanup_sdk(sdk_obj, *ids.values())
            for oid in op_ids:
                try:  # noqa: SIM105
                    sdk_obj._delete_point(oid)
                except Exception:
                    pass
            del sdk_obj


# ── Kind expansion — all 5 categories (#7849) ──────────────────────────────

class TestKindExpansionAllCategories:
    """Test PackRegistry.expand_kind covers all 5 kind categories."""

    def _registry(self):
        from tortoise.pack_registry import PackRegistry
        packs_dir = Path(__file__).resolve().parents[1] / "packs"
        r = PackRegistry(packs_dir)
        r.load_all()
        return r

    def test_object_kinds_expand(self):
        """Object kinds (WorkItem, Project) expand via SKOS BROADER / subclassOf."""
        registry = self._registry()

        # WorkItem → includes dev:issue, dev:pullRequest, pm:issue, pm:card, marketing:content, venture:actionItem
        # (product-strategy:feature was detached to core:Object per #15783 Owner Ruling #2)
        expanded = registry.expand_kind("WorkItem")
        assert "WorkItem" in expanded
        assert "dev:issue" in expanded
        assert "dev:pullRequest" in expanded
        assert "pm:issue" in expanded
        assert "pm:card" in expanded
        assert "product-strategy:feature" not in expanded
        assert "product-strategy:feature" in registry.expand_kind("Object")

        # Project → includes dev:epic, venture:program, marketing:campaign
        expanded = registry.expand_kind("Project")
        assert "Project" in expanded
        assert "dev:epic" in expanded
        assert "venture:program" in expanded

    def test_point_kinds_expand(self):
        """Promoted object kinds expand to Object root; read filters stay narrow (#11679)."""
        registry = self._registry()

        # product-strategy:jobToBeDone was promoted to objectKinds (#15147 S11),
        # so SKOS BROADER includes Object/core:Object while read_filter_kinds stays self-scoped.
        expanded = registry.expand_kind("product-strategy:jobToBeDone")
        assert "product-strategy:jobToBeDone" in expanded
        assert "Object" in expanded
        assert "product-strategy:jobToBeDone" in registry.read_filter_kinds(
            "product-strategy:jobToBeDone"
        )

    def test_event_kinds_listable(self):
        """Event kinds are registered and listable via list_all_kinds()."""
        registry = self._registry()
        all_kinds = registry.list_all_kinds()
        assert "eventKinds" in all_kinds
        # May be empty if no packs register events — that's OK
        assert isinstance(all_kinds["eventKinds"], list)

    def test_document_kinds_listable(self):
        """Document kinds are registered and listable via list_all_kinds()."""
        registry = self._registry()
        all_kinds = registry.list_all_kinds()
        assert "documentKinds" in all_kinds
        assert isinstance(all_kinds["documentKinds"], list)
        # product-strategy pack registers document kinds
        found = [k for k in all_kinds["documentKinds"]
                 if k.startswith("product-strategy:")]
        assert len(found) > 0, (
            f"Expected product-strategy document kinds, got: {all_kinds['documentKinds']}"
        )

    def test_action_kinds_listable(self):
        """Action kinds are registered and listable via list_all_kinds()."""
        registry = self._registry()
        all_kinds = registry.list_all_kinds()
        assert "actionKinds" in all_kinds
        assert isinstance(all_kinds["actionKinds"], list)

    def test_all_five_categories_present(self):
        """list_all_kinds returns all 7 kind categories (including subjectKinds/sourceKinds, #16414)."""
        registry = self._registry()
        all_kinds = registry.list_all_kinds()
        expected_keys = {
            "objectKinds", "eventKinds", "pointKinds",
            "documentKinds", "actionKinds",
            "subjectKinds", "sourceKinds",
        }
        assert set(all_kinds.keys()) == expected_keys

    def test_expand_kind_unknown_returns_self(self):
        """Unknown kind expands to [self] without crash."""
        registry = self._registry()
        expanded = registry.expand_kind("completely:unknown")
        assert expanded == ["completely:unknown"]

    def test_equivalence_bidirectional(self):
        """Equivalent kinds expand symmetrically."""
        registry = self._registry()
        dev_issue = registry.expand_kind("dev:issue")
        pm_task = registry.expand_kind("pm:issue")
        assert "pm:issue" in dev_issue
        assert "dev:issue" in pm_task


# ── #11679: the read paths match on the DOWN set, measured on a real graph ──

@pytest.mark.skipif(not FALKORDB_AVAILABLE, reason="FalkorDB not available")
class TestKindReadFilterReadPaths:
    """`query`/`paginated_query(kind=child)` must not match a parent's rows.

    Points stored with `pointKind='WorkItem'` (the broader kind) and
    `pointKind='dev:issue'` (its declared child) — the exact stored shape the
    #11667 review measured at `d26f3c6d`. The child filter returns only the
    child; the parent filter still returns both (#6146 DOWN reach).
    """

    def test_a_narrow_kind_query_does_not_return_a_broader_kinded_row(self):
        sdk = TortoiseSDK()
        created: list[str] = []
        try:
            broad = sdk._create_point("WorkItem", "a work item, not an issue")
            narrow = sdk._create_point("dev:issue", "an issue")
            created = [broad["id"], narrow["id"]]

            narrow_ids = {row["id"] for row in sdk._query(kind="dev:issue")}
            assert narrow["id"] in narrow_ids, (
                "query(kind='dev:issue') lost its OWN row — wrong-empty")
            assert broad["id"] not in narrow_ids, (
                "query(kind='dev:issue') returned a WorkItem row: the read "
                "filter carries the ancestor (#11679)")

            broad_ids = {row["id"] for row in sdk._query(kind="WorkItem")}
            assert {broad["id"], narrow["id"]} <= broad_ids, (
                "query(kind='WorkItem') lost a narrower kind's row — the DOWN "
                f"direction was over-narrowed (#6146): {broad_ids}")

            page = sdk._paginated_query(kind="dev:issue", limit=50)
            page_ids = {row["id"] for row in page["results"]}
            assert narrow["id"] in page_ids
            assert broad["id"] not in page_ids, (
                "paginated_query(kind='dev:issue') returned a WorkItem row")

            assert "WorkItem" not in sdk._read_filter_kinds("dev:issue")
            assert "WorkItem" in sdk._expand_kind("dev:issue")
        finally:
            _cleanup_sdk(sdk, *created)
            sdk.close()
