"""Venture domain pack (issue #2725, epic #2696) — manifest, state model, and
the two pack-fit layers.

What this file pins:

1. **Manifest validity + scope** — the pack compiles clean in the whole-registry
   catalog and declares the approved kind set: Objects hold STATE, Events are
   dated occurrences that carry no state, and no relation or chain step points
   at another pack. The ONE cross-pack link (#18054) is the symmetric SKOS
   `exactMatch` between `venture:fundingAgreement` and
   `finance:fundingAgreement`, declared through `depends_on: [finance]`.
2. **Kind coverage vs the domain's thing-types** — every recurring thing-type in
   the source corpus maps to a pack kind or a core kind, and the kinds that were
   deliberately excluded (CRM deal/opportunity, HR role opening) stay excluded.
   ⛔ The pilot corpus is PRIVATE customer data: this file contains no customer
   name, no portfolio-company name, no person, and no quoted corpus text. All
   fixtures are neutral and synthetic.
3. **The state/supersede shape** — a later claim must SUPERSEDE an earlier one;
   a re-mention can never resurrect a superseded Object; the current-state read
   excludes superseded Objects; and claims (Points) supersede rather than
   accumulate. This requirement is proven in two halves, deliberately: the
   pack-SHAPE half (Objects hold state, no pointKind is declared, Events are
   stateless) is DB-free and fails without the pack; the ENGINE half
   (supersession resolves to the latest version, a re-mention cannot resurrect)
   is pack-agnostic by construction — it pins the machinery the model relies on,
   and is named as such rather than pretending to be pack-specific.
4. **The two orthogonal pack-fit layers** — per-graph pack APPROVAL
   (`:PackInstall`) and per-item kind CLASSIFICATION (the kind index and the
   extraction master list) — are separate MECHANISMS: approval is a graph-scoped
   record, classification is a kind index. They are no longer UNCOUPLED, though:
   the caller resolves the graph's approval set and passes it to the compile as
   `installed_namespaces` (#5163), so approval narrows classification wherever a
   gate is resolved — and where none is (no `:PackInstall` records, or the
   `sdk=None` path), the catalog union stands. Classification still never reads
   `:PackInstall` records itself; the caller owns that lookup.
   Per-document domain detection is parked and asserted absent.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001
import yaml

from tests._live_utils import LIVE_URI_SKIP_REASON
from tortoise import extractor_v2 as v2
from tortoise.commit_ops import apply_supersessions
from tortoise.extractor_v2 import CHAINS, _PACK_TRIGGERS
from tortoise.pack_registry import (
    CANONICAL_OBJECT_KINDS,
    CORE_KINDS,
    PackRegistry,
    default_packs_dir,
)
from tortoise.pack_state import ensure_tenant_packs, get_tenant_packs
from tortoise.search_engine import fetch_point_epistemic_state
from tortoise.sdk import TortoiseSDK
from tortoise.value_extractor import compile_kind_index_spec


REPO_PACKS_DIR = Path(__file__).resolve().parents[1] / "packs"
VENTURE_MANIFEST = REPO_PACKS_DIR / "venture" / "manifest.yaml"
RAW_MANIFEST = yaml.safe_load(VENTURE_MANIFEST.read_text())

EXPECTED_OBJECT_KINDS = frozenset({
    "investment", "program", "asset", "fundingAgreement", "tranche",
    "condition", "actionItem",
})
EXPECTED_EVENT_KINDS = frozenset({
    "disbursement", "conditionMet", "actionItemCompleted",
})
EXPECTED_NAMESPACES = frozenset({
    "agent-ops", "dev", "finance", "gtm", "marketing", "pm", "portfolio",
    "product-strategy", "venture",
})


def _server_uri_set() -> bool:
    uri = os.environ.get("TORTOISE_DB_URI") or ""
    return uri.split("://", 1)[0] in {"docker", "redis", "rediss"} and bool(
        urlparse(uri).hostname)


requires_db = pytest.mark.skipif(not _server_uri_set(), reason=LIVE_URI_SKIP_REASON)


@pytest.fixture(scope="module")
def registry() -> PackRegistry:
    r = PackRegistry(default_packs_dir())
    n = r.load_all()
    assert n == len(EXPECTED_NAMESPACES), (
        f"expected {len(EXPECTED_NAMESPACES)} packs, got {n}: {r.errors}")
    assert not r.errors, f"whole-registry compile must be clean: {r.errors}"
    return r


@pytest.fixture(scope="module")
def venture(registry: PackRegistry):
    return registry.get_pack("venture")


@pytest.fixture
def sdk(tmp_path, force_sparse_tfidf):
    """A fresh graph per test (URI-less runs use the embedded carve-out)."""
    s = TortoiseSDK(db_path=str(tmp_path / "venture.db"),
                    namespace=f"test_venture_{os.urandom(4).hex()}")
    try:
        yield s
    finally:
        s.close()


def _object_state(sdk: TortoiseSDK, name: str):
    rows = sdk._get_proj().g.query(
        "MATCH (o:Object {name:$n}) RETURN o.status, o.supersededBy",
        params={"n": name}).result_set
    return list(rows[0]) if rows else None


def _object_names(results: list[dict]) -> set[str]:
    return {r.get("content") or r.get("name") for r in results}


# ── 1. Manifest validity + scope ─────────────────────────────────────────


class TestVentureManifest:
    def test_registry_compiles_clean_and_keeps_every_pack(self, registry):
        assert set(registry.packs) == set(EXPECTED_NAMESPACES)
        assert not registry.errors

    def test_pack_identity(self, venture):
        assert venture.namespace == "venture"
        assert venture.name == "Venture"
        assert venture.version == "0.1.0"
        assert venture.tier == "free"

    def test_kind_buckets_are_exactly_the_approved_set(self, venture):
        assert set(venture.object_kinds) == EXPECTED_OBJECT_KINDS
        assert set(venture.event_kinds) == EXPECTED_EVENT_KINDS
        # No pointKind is declared: belief rides the core `statement` kind so it
        # supersedes. No documentKinds: this pack names domain things, not file
        # shapes.
        assert set(venture.point_kinds) == set()
        assert set(venture.document_kinds) == set()

    def test_objects_and_events_are_disjoint(self, venture):
        assert not (set(venture.object_kinds) & set(venture.event_kinds))

    def test_subclass_parents_are_core_kinds(self, venture):
        assert venture.kind_subclasses == {
            "program": "Project",
            "actionItem": "WorkItem",
            "fundingAgreement": "agreement",
        }
        for parent in venture.kind_subclasses.values():
            assert parent in CORE_KINDS
            # A PascalCase parent is a core entity type; a lowercase parent is
            # legal only when it is a CANONICAL object kind - the registry's own
            # rule (`pack_registry.py`, relaxed by #2727). Asserting bare
            # PascalCase here is what let `fundingAgreement: Object` look
            # correct while making the pack's stated intent unreachable.
            assert parent[0].isupper() or parent in CANONICAL_OBJECT_KINDS

    def test_funding_agreement_claims_the_canonical_parent(self, venture):
        # POSITIVE on purpose. `fundingAgreement` subclasses the core `agreement`
        # kind: `agreement` is a canonical lowercase object kind, so the
        # subclassOf gate accepts it. The previous form asserted the OPPOSITE and
        # recorded the gate as rejecting lowercase canonical parents, which
        # stopped being true when #2727 relaxed the parent allowlist.
        assert venture.kind_subclasses["fundingAgreement"] == "agreement"
        assert "agreement" in CANONICAL_OBJECT_KINDS
        assert "agreement" in CORE_KINDS

    def test_no_cross_pack_references(self, venture):
        """Venture relations and chains stay within venture + core; the one
        declared cross-pack link is the #18054 symmetric SKOS exactMatch
        between venture:fundingAgreement and finance:fundingAgreement."""
        own_ns = {f"venture:{k}" for k in
                  (set(venture.object_kinds) | set(venture.event_kinds)
                   | set(venture.point_kinds) | set(venture.document_kinds))}
        own_bare = {k.split(":", 1)[1] for k in own_ns}
        core_forms = set(CORE_KINDS) | {f"core:{k}" for k in CORE_KINDS}
        allowed = own_ns | core_forms

        assert venture.kind_equivalences == {
            "fundingAgreement": ["finance:fundingAgreement"],
        }
        for rel in venture.relations:
            assert rel["fromKind"] in allowed, rel
            assert rel["toKind"] in allowed, rel
        for chain in venture.chains:
            for step in chain["steps"]:
                assert step in own_bare or step in CORE_KINDS, (chain["id"], step)

    def test_every_declared_kind_has_a_kind_def(self, venture):
        declared = (set(venture.object_kinds) | set(venture.event_kinds))
        assert declared <= set(venture.kind_defs)

    def test_relations_are_declared_and_resolvable(self, registry, venture):
        declared = {r["predicate"] for r in venture.relations}
        assert declared == {
            "funds", "gatedBy", "protects", "producedBy", "assignedTo",
            "hasPart", "holds", "grantedBy", "ownedBy", "addresses",
        }
        listed = {r["predicate"] for r in registry.list_relations()
                  if r.get("pack") == "venture"}
        assert listed == declared
        for rel in venture.relations:
            if rel["predicate"] == "ownedBy":
                assert rel.get("mechanism") is None
            else:
                assert rel["mechanism"] in ("IMPL", "NAND", "coherence")

    def test_investment_haspart_program_is_whole_to_part(self, registry, venture):
        """#16665: `investment` is the whole and `program` the part.

        ONTOLOGY §3.7: the declared edge is `Whole -[:hasPart]-> Part`, with
        `SEMANTICS_DIRECTIONS["hasPart"] == "<-"` (target→source, part→whole).
        The old `program --partOf--> investment` row was the inverse direction
        AND a separate `partOf` predicate, and failed `pack_hierarchy`'s ordered
        join against the declared `Investment → Program` hierarchy.
        """
        from tortoise.pack_hierarchy import declared_hierarchy
        from tortoise.pack_registry import effective_direction

        rows = [
            r for r in venture.relations
            if r["predicate"] == "hasPart" and r["fromKind"] == "venture:investment"
        ]
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["fromKind"] == "venture:investment"
        assert row["toKind"] == "venture:program"
        assert row["semantics"] == "hasPart"
        # whole -> part with the table's `<-` sense, not the old inverted edge
        assert effective_direction(row) == "<-"
        # the relation and the declared hierarchy are ONE declaration now
        joined = [h for h in declared_hierarchy(registry)
                  if h.pack == "venture"
                  and h.from_kind == "venture:investment"
                  and h.to_kind == "venture:program"]
        assert joined and joined[0].restates_relation is True

    def test_relation_semantics_use_the_closed_layer2_vocabulary(self, venture):
        """#16594: every `semantics` value is a closed Layer-2 meaning.

        `funds` and `holds` are Domain LABELS riding canonical meanings
        (`transacts` / `ownedBy`); declaring `semantics: funds|holds` was a
        retired-spelling warning on every load. The writable set is IMPORTED,
        never restated, so a change to the runtime allowlist is visible here."""
        from tortoise.pack_registry import SEMANTICS_DIRECTIONS, SEMANTICS_VALUES
        from tortoise.projection.edges import _VALID_EDGE_PREDICATES

        mapped = {
            "funds": "transacts",
            "gatedBy": "dependsOn",
            "protects": "related",
            "producedBy": "produces",
            "assignedTo": "managedBy",
            "hasPart": "hasPart",
            "holds": "ownedBy",
            "grantedBy": "transacts",
            "ownedBy": "ownedBy",
            "addresses": "addresses",
        }
        by_pred: dict[str, list[dict]] = {}
        for r in venture.relations:
            by_pred.setdefault(r["predicate"], []).append(r)
        assert set(by_pred) == set(mapped)
        for pred, sem in mapped.items():
            for row in by_pred[pred]:
                assert row["semantics"] == sem, (pred, row)
            assert sem in SEMANTICS_VALUES, (pred, sem)
            assert sem in SEMANTICS_DIRECTIONS, (pred, sem)
        # the labels are NOT meanings — they ride existing meanings
        assert "funds" not in SEMANTICS_VALUES
        assert "holds" not in SEMANTICS_VALUES
        assert "grantedBy" not in SEMANTICS_VALUES
        for pred in ("gatedBy", "producedBy", "protects", "assignedTo", "hasPart", "ownedBy"):
            assert by_pred[pred][0]["semantics"] in _VALID_EDGE_PREDICATES, pred
        # `holds` keeps its per-edge sense `<-` so ownedBy's default `->` cannot
        # invert the stake meaning (investment owns a stake in the Subject).
        assert by_pred["holds"][0]["direction"] == "<-"

    def test_extraction_config_is_declared(self, venture):
        assert venture.extraction["active"] is True
        # Empty = active for every source type. The meeting source kinds ARE in
        # the validator now (#2726 landed 2026-09-24 in 2d7af8bfc), so leaving
        # sourceTypes empty is a choice rather than a constraint — a pack that
        # declares an unregistered source type is still dropped.
        assert venture.extraction["sourceTypes"] == []
        assert venture.is_active_for("conversation") is True
        # Exactly two kinds carry a bounded classifier retry — the two the
        # evidence justifies (see test_enforcement.py's index-reachable retry
        # pin); every other kind inherits the pack default. Per-kind retry is
        # declared on the kindDefs, so the `enforcement.kinds` map stays empty
        # rather than restating the same choice on a second rung.
        assert venture.enforcement_for("asset") == "retry"
        assert venture.enforcement_for("condition") == "retry"
        for kind in ("investment", "program", "fundingAgreement", "tranche",
                     "actionItem", "disbursement", "conditionMet",
                     "actionItemCompleted"):
            assert venture.enforcement_for(kind) == "warn", kind
        assert venture.extraction["enforcement"]["kinds"] == {}

    def test_memory_granularity_declares_durable_and_ephemeral(self):
        # Read from the raw manifest: memory_granularity is an `ontology:` key
        # (a top-level one is silently ignored).
        g = RAW_MANIFEST["ontology"]["memory_granularity"]
        assert "Durable" in g and "Ephemeral" in g

    def test_pack_declares_no_value_surface(self):
        """The per-kind value-field surface is #2818 (behind #2782); this pack
        declares none: inventing one here is how a second, divergent mechanism
        starts.

        The FOLD surface is the opposite case now — #2729 landed it, and this
        pack declares it deliberately. It is pinned POSITIVELY by
        ``TestStateSupersedeShape`` (the per-kind ``statuses``/``folds`` blocks)
        rather than forbidden here; only the TOP-LEVEL spellings stay forbidden,
        because the declaration belongs on each ``kindDef``.
        """
        forbidden = {"pipeline", "pipelines", "statusFolds", "statuses",
                     "folds", "values", "valueFields", "domainDetection"}
        assert not (set(RAW_MANIFEST["ontology"]) & forbidden)
        # ⛔ #11824 S0: `pipeline` LEFT this per-kind forbidden set, and it is
        # the STATE surface on the position axis rather than a value surface —
        # a kind's own words are its pipeline stages now (design §3.2/§4), so
        # forbidding the key would forbid the model. `pipelines` (plural, the
        # retired top-level spellings) stays forbidden: the declaration belongs
        # on each `kindDef`.
        from tortoise.pack_registry import normalize_concepts_ontology

        _norm = normalize_concepts_ontology(RAW_MANIFEST["ontology"], "venture")
        for kind, kd in _norm["kindDefs"].items():
            forbidden_kind = {"pipelines", "statusFolds", "valueFields", "domainDetection"}
            if kind != "fundingAgreement":
                forbidden_kind.add("values")
            assert not (set(kd) & forbidden_kind), (kind, kd)
        assert [v["name"] for v in _norm["kindDefs"]["fundingAgreement"]["values"]] == [
            "committedAmount", "creditAllocation",
        ]


# ── 2. Kind coverage vs the domain's thing-types ─────────────────────────


# Recurring thing-types the source corpus yields → the kind that covers each.
# The right-hand side must resolve to a kind of this pack or a core kind.
CORPUS_THING_TYPE_COVERAGE = {
    "the fund's stake in a backed company": "venture:investment",
    "the backed company / a counterparty (an actor)": "Subject",
    "a multi-milestone initiative under a stake": "venture:program",
    "a produced product / technology / dataset": "venture:asset",
    "a patent family or other protected IP": "venture:asset",
    "a grant / term of award / round / loan": "venture:fundingAgreement",
    "a scheduled parcel of committed funds": "venture:tranche",
    "a gating requirement on a parcel (e.g. a spend threshold)": "venture:condition",
    "a dated release of funds": "venture:disbursement",
    "the dated satisfaction of a gate": "venture:conditionMet",
    "an owned, dated commitment from a meeting": "venture:actionItem",
    "the dated closing of a commitment": "venture:actionItemCompleted",
    "a person (owner, board member, candidate)": "Subject",
    "a claim or opinion about any of the above": "statement",
    "'milestone' in its licensing-payment sense": "venture:tranche",
}

# Thing-types deliberately NOT in this pack, with the domain that owns them.
EXCLUDED_THING_TYPES = {
    # CRM: a stage pipeline over counterparties is CRM vocabulary.
    "opportunity": "crm",
    "deal": "crm",
    "pipeline": "crm",
    # HR: hiring needs are carried as action items until an HR pack exists.
    "roleOpening": "hris",
    "candidate": "hris",
    "interview": "hris",
    # #2767: `milestone` is a CORE event kind (reached at a moment), so it is
    # owned by core — neither venture nor pm declares it.
    "milestone": "core",
}


class TestKindCoverage:
    @staticmethod
    def _known_kinds(registry: PackRegistry) -> set[str]:
        # list_all_kinds() is a dict keyed by bucket (objectKinds, eventKinds, …)
        # with namespaced values.
        return set().union(*registry.list_all_kinds().values()) | set(CORE_KINDS)

    def test_every_corpus_thing_type_resolves_to_a_known_kind(self, registry):
        known = self._known_kinds(registry)
        unmapped = {tt: k for tt, k in CORPUS_THING_TYPE_COVERAGE.items()
                    if k not in known}
        assert not unmapped, f"thing-types without a real kind: {unmapped}"

    def test_coverage_uses_the_pack_not_only_core(self, venture):
        targets = set(CORPUS_THING_TYPE_COVERAGE.values())
        pack_targets = {t for t in targets if t.startswith("venture:")}
        # The pack must be doing real work: ≥ 8 of the thing-types resolve to a
        # pack kind rather than falling back to a core kind.
        assert len(pack_targets) >= 8
        declared = set(venture.object_kinds) | set(venture.event_kinds)
        for t in pack_targets:
            assert t.split(":", 1)[1] in declared

    def test_excluded_thing_types_are_not_declared(self, venture):
        declared = (set(venture.object_kinds) | set(venture.event_kinds)
                    | set(venture.point_kinds) | set(venture.document_kinds))
        for kind in EXCLUDED_THING_TYPES:
            assert kind not in declared, (
                f"'{kind}' belongs to another domain and must not be declared here")

    def test_full_ontology_layers_are_representable(self, venture, registry):
        """Requirement: the model uses all four layers — Subjects, Objects
        (state), Points, Events — and Events carry no state."""
        # Subjects: core; the pack attaches to them rather than redeclaring them.
        assert {r["toKind"] for r in venture.relations} & {"Subject"}
        # Objects: the state carriers.
        assert venture.object_kinds
        # Events: the dated layer.
        assert venture.event_kinds
        # Points: claims ride the core claim kind — this pack declares none, so a
        # claim about a venture Object is a `statement` that supersedes, not a
        # pack-owned point kind that accumulates.
        assert venture.point_kinds == []
        assert "statement" in CORE_KINDS
        assert "statement" in self._known_kinds(registry)


# ── 3. The state / supersede shape ───────────────────────────────────────


class TestStateSupersedeShape:
    def test_every_object_kind_declares_a_lifecycle(self, venture):
        # #2729 landed the machine-readable per-kind lifecycle surface —
        # `kindDefs[<kind>].statuses` (the closed status vocabulary) — and #11824
        # S0 moved each kind's own words onto `kindDefs[<kind>].pipeline` (the
        # position axis; `status` is the four-word lifecycle vocabulary now).
        # EITHER declaration is the machine-readable lifecycle; the prose
        # "Lifecycle: …" in the description stays as extractor prompt material
        # and is still asserted, but it is not the only declaration.
        for kind in venture.object_kinds:
            spec = venture.kind_defs[kind]
            stages = (spec.get("pipeline") or {}).get("stages") or []
            statuses = spec.get("statuses")
            assert stages or statuses, f"{kind}: no declared state surface (#2729)"
            if statuses:
                assert all(isinstance(s, str) and s for s in statuses), kind
                assert len(set(statuses)) == len(statuses), kind
            if stages:
                ids = [st["id"] for st in stages]
                assert all(isinstance(i, str) and i for i in ids), kind
                assert len(set(ids)) == len(ids), kind
            desc = spec["description"]
            assert "Lifecycle:" in desc, kind
            assert "→" in desc, kind

    def test_declared_folds_target_declared_states_and_events(self, venture):
        """#2729: every fold is internally consistent and its event exists.

        ⛔ AXIS-AWARE since #11824 S0: a `stage`-targeted fold must name a stage
        of the kind's declared `pipeline`, a `status`-targeted one a declared
        `statuses` value. Reading only `statuses` KeyErrors on every migrated
        kind (this pack migrated all seven).
        """
        for kind in venture.object_kinds:
            spec = venture.kind_defs[kind]
            statuses = set(spec.get("statuses", []))
            stages = {st.get("id") for st in
                      (spec.get("pipeline") or {}).get("stages") or ()}
            for fold in spec.get("folds", []):
                if "stage" in fold:
                    assert fold["stage"] in stages, (kind, fold)
                else:
                    assert fold["status"] in statuses, (kind, fold)
                local = fold["event"].partition(":")[2] or fold["event"]
                assert local in venture.event_kinds, (kind, fold)

    def test_no_event_kind_declares_state(self, venture):
        for kind in venture.event_kinds:
            desc = venture.kind_defs[kind]["description"]
            assert "Lifecycle:" not in desc, kind
            assert "carries no state" in desc or "no state" in desc, kind

    def test_store_as_puts_state_on_entities_and_facts_on_events(self, venture):
        for kind in venture.object_kinds:
            assert venture.store_as(kind) == "entity", kind
        for kind in venture.event_kinds:
            assert venture.store_as(kind) == "event", kind

    def test_money_state_is_on_the_tranche_object_not_the_event(self, venture):
        tranche = venture.kind_defs["tranche"]["description"]
        disb = venture.kind_defs["disbursement"]["description"]
        assert "conditions-met" in tranche and "released" in tranche
        assert "state carrier" in tranche
        assert "Event" in disb and "no state" in disb

    @requires_db
    def test_object_supersession_leaves_only_the_latest_state_live(self, sdk):
        """A later STATE VERSION of one logical entity supersedes the earlier one,
        so "what is the release position?" has exactly one answer.

        Shape the engine actually implements: Objects are name-keyed, so two
        versions of one thing cannot share a name — a state change is a NEW
        Object linked to the old one by supersession. This test is
        pack-agnostic by construction (it pins the engine contract the pack's
        model rides); the pack-shape half of the requirement is pinned by the
        DB-free tests above.
        """
        # #11824 S0: `pending`/`released` are POSITIONS — the tranche kind's
        # pipeline stages — not lifecycle words, so a create names a lifecycle
        # word. This test's subject is SUPERSESSION (the engine's state-version
        # fold), not the vocabulary, and supersession is unchanged.
        sdk._create_object("Tranche T2 — pending", objectKind="venture:tranche",
                          status="live")
        sdk._create_object("Tranche T2 — released", objectKind="venture:tranche",
                          status="live")

        warns: list[str] = []
        applied = apply_supersessions(
            sdk._get_proj(), sdk,
            [{"superseded": "Tranche T2 — pending",
              "supersedes_by": "Tranche T2 — released",
              "evidence": "the parcel was released"}],
            session_id="sess_tranche", warn=warns.append)
        assert applied == 1, warns

        assert _object_state(sdk, "Tranche T2 — pending") == [
            "superseded", "Tranche T2 — released"]
        assert _object_state(sdk, "Tranche T2 — released") == ["live", None]

        # The CURRENT-STATE read carries only the latest claim.
        live = sdk._recall_state(kind="venture:tranche", object_centric=True,
                                limit=10)
        assert "Tranche T2 — released" in _object_names(live)
        assert "Tranche T2 — pending" not in _object_names(live)
        # …and history is still reachable explicitly.
        hist = sdk._recall_state(kind="venture:tranche", object_centric=True,
                                limit=10, include_superseded=True)
        assert "Tranche T2 — pending" in _object_names(hist)

    @requires_db
    def test_a_re_mention_cannot_resurrect_a_superseded_object(self, sdk):
        """The clobber guard: append-without-supersede must not be able to make
        a superseded state current again."""
        # #11824 S0: `unmet`/`met` are the condition kind's STAGES; the create
        # names a lifecycle word (the subject here is the resurrection guard).
        sdk._create_object("Condition C1", objectKind="venture:condition",
                          status="live")
        sdk._create_object("Condition C2", objectKind="venture:condition",
                          status="live")
        apply_supersessions(
            sdk._get_proj(), sdk,
            [{"superseded": "Condition C1", "supersedes_by": "Condition C2",
              "evidence": "the spend threshold was met"}],
            session_id="sess_cond", warn=lambda _m: None)
        assert _object_state(sdk, "Condition C1") == ["superseded", "Condition C2"]

        # A later meeting re-mentions the old condition.
        sdk.create_entity("object", "Condition C1",
                          objectKind="venture:condition", status="live")
        assert _object_state(sdk, "Condition C1")[0] == "superseded"

    @requires_db
    def test_a_state_claim_supersedes_rather_than_accumulates(self, sdk):
        """The Point half of the model: a later claim supersedes the earlier one,
        so the graph never holds two competing current answers. The pack declares
        NO pointKind by design — a claim about a venture Object is a core
        `statement` — so this pins the claim layer, not a pack kind."""
        old = sdk._create_point("statement", "Tranche T2 is still pending")
        new = sdk._create_point("statement", "Tranche T2 was released")
        sdk._supersede_point(old["id"], new["id"])

        state = fetch_point_epistemic_state(sdk._get_proj().g, [old["id"], new["id"]])
        assert state[old["id"]]["status"] == "superseded"
        assert state[old["id"]]["superseded_by"]["id"] == new["id"]
        # The successor is the current claim — it is not itself superseded.
        assert state[new["id"]]["status"] != "superseded"


# ── 4. The two orthogonal pack-fit layers ────────────────────────────────


class TestPackFitLayers:
    """Layer (a) APPROVAL: which packs a graph allows — per graph.
    Layer (b) CLASSIFICATION: which approved kind an item gets — per item.

    The two must not be conflated: approval is graph-scoped and lives in
    `:PackInstall`; classification is a kind index that is catalog-scoped until a
    resolved approval set narrows it (#5163). Per-document domain detection (a
    third mechanism) is parked and asserted absent.
    """

    def test_classification_index_is_catalog_scoped(self, registry):
        spec = compile_kind_index_spec()
        venture_kinds = {f"venture:{k}" for k in
                         set(registry.get_pack("venture").object_kinds)
                         | set(registry.get_pack("venture").event_kinds)}
        missing = venture_kinds - set(spec)
        assert not missing, f"classifier cannot see: {missing}"
        assert spec["venture:tranche"]["section"] == "objects"

    def test_classification_takes_a_resolved_set_not_a_graph(self):
        """Classification takes the approval set as a RESOLVED collection.

        This replaces an assertion that the compile takes no approval input at
        all, which #5163 made false: `installed_namespaces` IS the approval
        input. The surviving structural claim is the one that still matters —
        the compile is handed a plain collection of namespaces, never an sdk or
        a graph object, so the `:PackInstall` lookup stays with the caller and
        the compile stays a pure function of its inputs.
        """
        import inspect
        params = set(inspect.signature(compile_kind_index_spec).parameters)
        assert "installed_namespaces" in params, (
            "the approval input must be nameable — a caller cannot gate what it "
            "cannot pass")
        assert not (params & {"sdk", "graph", "graph_name", "namespace", "team"}), (
            "the compile must not do the :PackInstall lookup itself")

    @requires_db
    def test_approval_is_per_graph(self, tmp_path, force_sparse_tfidf):
        a = TortoiseSDK(db_path=str(tmp_path / "a.db"),
                        namespace=f"test_venture_appr_a_{os.urandom(4).hex()}")
        b = TortoiseSDK(db_path=str(tmp_path / "b.db"),
                        namespace=f"test_venture_appr_b_{os.urandom(4).hex()}")
        try:
            ensure_tenant_packs(a, starter=["venture"])
            ensure_tenant_packs(b, starter=["dev"])

            assert [p["namespace"] for p in get_tenant_packs(a)] == ["venture"]
            assert [p["namespace"] for p in get_tenant_packs(b)] == ["dev"]
        finally:
            a.close()
            b.close()

    def test_a_resolved_approval_set_gates_the_index(self):
        """The flip this file was written to announce (#5163) — the DB-free arm.

        An earlier version asserted the OPPOSITE — that the venture kinds stay
        visible regardless of approval — and stated that "when per-graph approval
        starts gating classification, this assertion MUST flip". #5163 is that
        change, so this is the flip.

        Deliberately NOT behind `@requires_db`: the assertion is about the compile
        and its approval input, needs no graph, and a skipped test asserts
        nothing. The write gate (S5) is not asserted here — `create_object` reads
        no gate, so an assertion on it would prove nothing; that gate is covered
        by `tests/test_vocab_gating_callers_5163.py`. The "no `:PackInstall`
        records resolves `None`" arm is likewise NOT asserted from here: a test
        that called `get_tenant_packs(sdk)` for it would be self-defeating, since
        that helper WRITES the starter records on a fresh graph, so the
        no-records state would be gone before the assertion ran. That arm lives
        in `tests/test_vocab_gating_by_graph.py::TestGraphInstalledNamespaces::
        test_absent_records_returns_none_and_leaves_the_prompt_untouched`.
        """
        assert "venture:tranche" in compile_kind_index_spec()

        # The gate compares BARE namespaces (`ns not in _gate`,
        # tortoise/value_extractor.py:328) — never `"ns:"`. A `"dev:"` literal
        # therefore drops EVERY catalog pack, and a one-directional assertion
        # would pass for that wrong reason; measured, it leaves only
        # `core`/`statement`. So assert both directions: the excluded pack's kinds
        # go, and the approved packs' kinds stay.
        starters = frozenset({"dev", "marketing", "product-strategy",
                              "pm", "agent-ops"})
        gated = compile_kind_index_spec(installed_namespaces=starters)
        assert not [k for k in gated if str(k).startswith("venture:")], (
            "venture kinds survived an approval set that excludes the pack")
        # All five, not just one: a gate that over-narrows to a single pack while
        # dropping the other four is invisible to a `dev`-only check (measured —
        # mutating the gate to `ns != "dev"` leaves such an assertion green).
        kept = {str(k).split(":")[0] for k in gated if ":" in str(k)}
        assert starters <= kept, (
            f"the gate over-narrowed — an approved pack's kinds went missing: "
            f"{sorted(starters - kept)}")

    def test_no_per_document_domain_detection(self):
        """Requirement: per-document 'domain detection' is parked. Classification
        picks a kind per item; it must not pick a pack per document."""
        for attr in ("detect_domain", "domain_detect", "pack_selector",
                     "select_pack_for_document"):
            assert not hasattr(v2, attr), attr
        assert not (set(RAW_MANIFEST["ontology"])
                    & {"domainDetection", "domains", "detector"})

    def test_domain_pack_exposure_is_keyword_gated_not_document_gated(self):
        """`_PACK_TRIGGERS` is the compact-mode story-keyword heuristic — it is
        per-story token selection, not per-document domain detection, and the
        venture namespace must have an entry so it is gateable like the
        starters."""
        assert "venture:" in _PACK_TRIGGERS
        assert all(isinstance(t, str) for t in _PACK_TRIGGERS["venture:"])
        selected = v2._select_pack_kinds(
            "the board discussed the grant and its second tranche",
            {"venture:tranche": "x", "dev:code": "y"})
        assert "venture:tranche" in selected
        assert "dev:code" not in selected


# ── 5. Wiring guards (these fail against the pre-change tree) ────────────


class TestPackWiringGuards:
    def test_every_shipped_pack_namespace_reaches_the_extraction_master_list(
            self, registry):
        """A pack whose namespace never reaches ``pack_kinds`` is not offered by
        the PROMPT. This is the guard for that class of bug, not just venture.

        Scope of the claim, measured: a namespace absent from ``pack_kinds`` is
        not necessarily invisible to the extractor. A kind declared only via
        ``objectKinds``/``documentKinds``/``eventKinds`` (no ``kindDefs``)
        contributes no ``pack_kinds`` key yet IS classifier-assignable — measured
        on this tree, `dev:apiSpec` (a `documentKind`), `marketing:keyword` and
        `pm:kanbanBoard` are all in ``compile_kind_index_spec()`` while absent from
        ``pack_kinds``. So the documented direction is the narrower one: absent
        here means the prompt cannot offer it, NOT that the pack ships inert. The
        other direction (a namespace present in the brief but dropped by the
        gate) is a different seam, covered by
        `tests/test_vocab_gating_callers_5163.py`.

        The pack-kind set is derived from the compiled value brief (#5165), so
        the default (ungated catalog-union) path must carry every shipped
        namespace — with ONE recorded exception since #14936 (below).

        #14936 — `agent-ops` is the exception, and it is not a waiver of the
        guard's claim. Promoting `rule` to `core:rule` removed the pack's only
        `kindDefs` entry (the #2786 canonical-collision guard forbids it), and a
        brief key is minted per kindDef, so the pack now contributes no
        `pack_kinds` row. Its remaining path to the extractor is the core kind
        (always offered), the classifier index (FIX L synthesises
        `agent-ops:ruleRevised`), and `memory_granularity` + its chain. The
        exception is asserted in BOTH directions below, so it cannot go stale: if
        the pack ever declares a kindDef again, this guard reds.
        """
        master = v2.build_master_list()
        master_ns = {k.split(":", 1)[0] for k in master["pack_kinds"]}
        core_only_packs = {"agent-ops"}
        assert not (registry.get_pack("agent-ops").kind_defs), (
            "the agent-ops exception above exists ONLY while the pack declares no "
            "kindDef — it declares one again, so it must be offered by pack_kinds")
        missing = [ns for ns in registry.packs
                   if ns not in master_ns and ns not in core_only_packs]
        assert not missing, (
            f"packs not offered by the prompt (absent from pack_kinds): {missing}")
        # …and the excepted pack is not INERT: its remaining prompt surfaces exist.
        assert master["memory_granularity"].get("agent-ops"), (
            "agent-ops reaches the prompt through memory_granularity — if that "
            "disappeared too, the pack would change nothing about the prompt")
        assert "agent-ops:ruleRevised".lower() in {
            f.lower() for f in v2._event_kind_forms(
                dict(master, pack_kinds={}, _installed_namespaces={"agent-ops"}))
        }

    def test_venture_kinds_are_in_the_master_list_and_its_forms(self):
        master = v2.build_master_list()
        pack_kinds = set(master["pack_kinds"])
        expected = {f"venture:{k}" for k in
                    EXPECTED_OBJECT_KINDS | EXPECTED_EVENT_KINDS}
        assert expected <= pack_kinds, sorted(expected - pack_kinds)
        forms = v2.master_kind_forms(master)
        assert expected <= forms

    def test_declared_chains_agree_with_the_canonical_chain_table(self, venture):
        """Packs declare their chains in the manifest AND (for prompt guidance)
        in the canonical `CHAINS` table — the dev/marketing/product-strategy
        pattern. The two must not drift."""
        assert venture.chains
        for chain in venture.chains:
            cid = chain["id"]
            assert cid in CHAINS, cid
            assert CHAINS[cid]["path"] == chain["steps"], cid
            assert CHAINS[cid]["note"]

    def test_venture_chains_do_not_trigger_completeness_notes(self):
        """A stake with no programme yet, a tranche whose release is not
        discussed in the same meeting, and an action item that does not close in
        the meeting that opened it are all NORMAL. The completeness contract
        ('first emitted step requires the next') would fire on ordinary captures,
        so the venture chains are canonical and exempt — this test pins that."""
        notes = v2.validate_chain_completeness({
            "entities": [{"kind": "venture:investment"},
                         {"kind": "venture:tranche"},
                         {"kind": "venture:actionItem"}],
        })
        assert [n for n in notes if n["chain"].startswith("venture")] == []
