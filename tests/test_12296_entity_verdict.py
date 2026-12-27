"""#12296 — the verdict step over noun candidates: three bands, hard vetoes, and
the closure guard.

The defect this file exists to keep closed
------------------------------------------
**D-1** (`#12186` comment `6839898289`, same root as `#12244`). `apply_entity_merge`
is non-destructive: the retired carrier keeps its `name` and gains `resolved_from`,
and it writes **no** `status` (`entity_resolver.apply_entity_merge`'s candidate
props). `:Object` is
full-text indexed on `name` alone and the FTS leg filters `status` only
(`search_engine.py:2998-3022`) — so a name search returns the survivor AND the
carrier, and the capture path's candidate set never consulted the resolver. A
mention could therefore bind to the node the merge already retired. **The first
half of this file is the guard that closes it**, tested the way it fails: on a
graph that really holds a merged pair.

The second half is the verdict's own vocabulary — the bands, the hard vetoes and
the closure re-verification (M-4) — pinned as pure functions so a rule change is
visible without a graph.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise import entity_verdict as verdict
from tortoise import extractor_v2 as v2
from tortoise import failure_policy as _failure_policy
from tortoise.entity_resolver import apply_entity_merge

# ── helpers ───────────────────────────────────────────────────────────────


def _create_object(sdk, node_id: str, name: str, kind: str = "core:plan",
                   **extra) -> None:
    props = {"id": node_id, "name": name, "objectKind": kind,
             "status": "live", "createdAt": "2026-01-01", **extra}
    assigns = ", ".join(f"{k}: ${k}" for k in props)
    sdk._get_proj().g.query(f"CREATE (n:Object {{{assigns}}})", params=props)


def _merged_pair(sdk, carrier_id: str = "obj-carrier",
                 survivor_id: str = "obj-survivor",
                 carrier_name: str = "the team",
                 survivor_name: str = "Acme Holdings",
                 carrier_kind: str = "core:plan",
                 survivor_kind: str = "core:plan") -> None:
    _create_object(sdk, carrier_id, carrier_name, kind=carrier_kind)
    _create_object(sdk, survivor_id, survivor_name, kind=survivor_kind)
    apply_entity_merge(sdk, carrier_id, survivor_id,
                       method="exact", similarity=1.0)


class _RowStub:
    def __init__(self, rows):
        self.result_set = rows


# ── D-1: the candidate set excludes what a merge retired ─────────────────


class TestThePriorSetNeverCarriesARetiredNode:
    def test_the_guard_tests_resolved_from_and_replaces_the_carrier(self, sdk_factory):
        """The one thing that is non-negotiable (#12296).

        After a real `apply_entity_merge`, a prior row naming the CARRIER must
        come out naming the SURVIVOR — same id, survivor's name, survivor's kind —
        and the result must hold ONE row for the pair, not two.
        """
        sdk = sdk_factory()
        _merged_pair(sdk)
        rows = [
            {"id": "obj-carrier", "name": "the team", "kind": "core:plan"},
            {"id": "obj-survivor", "name": "Acme Holdings", "kind": "core:plan"},
        ]
        out = v2._current_entity_priors(
            sdk, rows, {"obj-carrier": "Object", "obj-survivor": "Object"})
        assert [r["id"] for r in out] == ["obj-survivor"], out
        assert out[0]["name"] == "Acme Holdings"
        # The pair is ONE entity, so one row — the carrier must not consume a
        # slot in the verdict's candidate set and be re-offered as a duplicate.
        assert len(out) == 1

    def test_a_carrier_alone_still_yields_the_survivor(self, sdk_factory):
        """Replacement, not deletion.

        The FTS query only matched the carrier's spelling (`the team` vs
        `Acme Holdings`), so the carrier is the only row S3 returns. Dropping it
        would report the mention as a measured ABSENCE and the run would mint a
        duplicate — the failure this guard must not trade the defect for.
        """
        sdk = sdk_factory()
        _merged_pair(sdk)
        out = v2._current_entity_priors(
            sdk, [{"id": "obj-carrier", "name": "the team", "kind": "core:plan"}],
            {"obj-carrier": "Object"})
        assert [(r["id"], r["name"]) for r in out] == [
            ("obj-survivor", "Acme Holdings")], out

    def test_the_folded_row_carries_the_survivor_s_kind_not_the_carrier_s(
            self, sdk_factory):
        """The fold replaces the row with the SURVIVOR's kind — and that is
        load-bearing, not cosmetic.

        Phase 1's name rungs are kind-gated, so a folded row carrying the
        CARRIER's kind makes a mention spelled exactly like the SURVIVOR miss
        `exact`/`bare`; the survivor's own name is not in its `aliases[]` (the
        merge writes the CARRIER's spelling there), so the mention falls to phase
        2, where `kind_conflict` fires against the carrier's kind → `HOLD_VETOED`
        → dropped (an entity hold is not carried forward).

        ⛔ Discriminating on purpose: every other test here creates BOTH nodes with
        the same kind, so a fold that kept `row["kind"]` instead of the
        survivor's would pass all of them — the defect this file exists to keep
        closed would be invisible.
        """
        sdk = sdk_factory()
        _merged_pair(sdk, carrier_kind="core:plan", survivor_kind="core:org")
        out = v2._current_entity_priors(
            sdk, [{"id": "obj-carrier", "name": "the team",
                   "kind": "core:plan"}],
            {"obj-carrier": "Object"})
        assert [(r["id"], r["kind"]) for r in out] == [
            ("obj-survivor", "core:org")], out
        # …and the survivor's own spelling still resolves on the NAME rung at the
        # survivor's kind — the path a carrier-kind fold closes.
        hit, mode = v2._find_existing_entity(out, "Acme Holdings", "core:org")
        assert (hit["id"], mode) == ("obj-survivor", "exact"), (hit, mode)

    def test_an_unmerged_graph_is_untouched(self, sdk_factory):
        sdk = sdk_factory()
        _create_object(sdk, "obj-a", "the plan")
        _create_object(sdk, "obj-b", "the ledger")
        rows = [{"id": "obj-a", "name": "the plan", "kind": "core:plan"},
                {"id": "obj-b", "name": "the ledger", "kind": "core:plan"}]
        out = v2._current_entity_priors(
            sdk, rows, {"obj-a": "Object", "obj-b": "Object"})
        assert [r["id"] for r in out] == ["obj-a", "obj-b"]

    def test_the_survivor_is_kept_even_when_it_is_terminal(self, sdk_factory):
        """The terminal-inclusive prior is load-bearing (#3301) and NOT this guard's
        business: this leg deliberately opts back INTO terminal entities so
        `apply_supersessions` can reach its idempotency branch. Retiring the
        carrier is a different question from terminal status, and a guard that
        conflated them would silently drop the prior set it exists to protect.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-carrier", "the team")
        _create_object(sdk, "obj-survivor", "Acme Holdings",
                       status="superseded")
        apply_entity_merge(sdk, "obj-carrier", "obj-survivor",
                           method="exact", similarity=1.0)
        out = v2._current_entity_priors(
            sdk, [{"id": "obj-carrier", "name": "the team", "kind": "core:plan"}],
            {"obj-carrier": "Object"})
        assert [r["id"] for r in out] == ["obj-survivor"]

    def test_a_search_that_cannot_read_raises_rather_than_returning_the_carrier(
            self, sdk_factory):
        """Cannot-answer is not an answer (`entity_resolver.py:562-572`).

        Returning the PRE-hop rows on a failed read is the one outcome this guard
        exists to prevent, and it would look like a successful resolve.
        """
        sdk = sdk_factory()

        class _Boom:
            def query(self, *_a, **_kw):
                raise RuntimeError("graph gone")

        class _Proj:
            g = _Boom()

        sdk._proj = _Proj()
        sdk._get_proj = lambda: _Proj()
        with pytest.raises(RuntimeError):
            v2._current_entity_priors(
                sdk, [{"id": "obj-carrier", "name": "the team", "kind": ""}],
                {"obj-carrier": "Object"})

    def test_a_client_with_no_projection_is_skipped(self):
        """A lightweight test double holds no `resolved_from` state to test."""
        class _NoProj:
            pass

        rows = [{"id": "obj-a", "name": "the plan", "kind": ""}]
        assert v2._current_entity_priors(_NoProj(), rows, {"obj-a": "Object"}) == rows

    def test_a_fold_failure_is_PARTIAL_and_keeps_the_rows_it_did_resolve(
            self, sdk_factory, monkeypatch):
        """The ENTRY POINT's contract, not the helper's — and the right GRADE.

        Not `degraded`: `degraded` means the search never got through its FIRST
        query and therefore carries ZERO priors, and `_render_search_results`
        acts on it by withholding every prior AND telling the gap reviewer the
        lookup did not run. Here the queries RAN and their point/event priors are
        real, so the honest grade is PARTIAL (#5095 §4.4 G3): keep what the fold
        resolved, record the entity legs as failed, and never emit a pre-hop row.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-good", "the ledger")
        depth = v2._PRIOR_HOP_BOUND + 2
        graph = sdk._get_proj().g
        for i in range(depth):
            _create_object(sdk, f"obj-d{i}", f"deep {i}")
        for i in range(depth - 1):
            graph.query("MATCH (n:Object {id:$id}) SET n.resolved_from = $r",
                        params={"id": f"obj-d{i}", "r": f"obj-d{i + 1}"})
        monkeypatch.setattr(v2, "_is_searchable_backend",
                            lambda mode, sdk=None: True)
        # The good row comes FIRST, so the fold has already resolved it when the
        # unresolvable row is met — the per-row failure must not discard it.
        monkeypatch.setattr(
            v2, "_fts_rows",
            lambda *a, **kw: [{"id": "obj-good", "name": "the ledger",
                               "kind": "core:plan"},
                              {"id": "obj-d0", "name": "deep 0",
                               "kind": "core:plan"}])
        search = v2.search_graph(sdk, {"entities": [{"name": "the ledger"}]},
                                 "the story", max_queries=15, limit=3)
        assert search["degraded"] is False, search
        assert [r["id"] for r in search["entities"]] == ["obj-good"], search
        assert "prior-set fold" in (search["reason"] or "")
        assert _failure_policy.lookup_state(search) == _failure_policy.LOOKUP_PARTIAL
        # The counters must stay consistent (`ran + failed <= derived`), or the S4
        # note blames the query BUDGET in a run where every query ran.
        cov = search["query_coverage"]
        for leg in ("object", "event", "point"):
            assert cov["ran"].get(leg, 0) + cov["failed"].get(leg, 0) <= \
                cov["derived"].get(leg, 0), cov
        # …and the impaired ENTITY leg is the one the note names.
        assert "object" in _failure_policy._short_legs(search), cov
        # An entity candidate's fixpoint was NOT established, so its own query
        # must not read as "ran and matched nothing": found None, never false.
        assert v2._candidate_covered(search, "object", "the ledger") is False

    def test_a_chain_longer_than_the_hop_bound_is_cannot_answer(self, sdk_factory):
        """A chain the bound cannot resolve must NOT be emitted as a carrier.

        `apply_entity_merge` hops the survivor first, so a chain longer than 1
        cannot be CREATED — a longer one is a corrupt/legacy record, i.e. exactly
        when a silent misreport is worst. The row's fixpoint is unknown, so the
        honest answer is cannot-answer — carrying the rows already folded, so one
        bad row cannot void the whole prior set.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-good", "the ledger")
        depth = v2._PRIOR_HOP_BOUND + 2
        graph = sdk._get_proj().g
        for i in range(depth):
            _create_object(sdk, f"obj-c{i}", f"link {i}")
        for i in range(depth - 1):
            graph.query("MATCH (n:Object {id:$id}) SET n.resolved_from = $r",
                        params={"id": f"obj-c{i}", "r": f"obj-c{i + 1}"})
        rows = [{"id": "obj-good", "name": "the ledger", "kind": ""},
                {"id": "obj-c0", "name": "link 0", "kind": ""}]
        with pytest.raises(v2._PriorFoldUnresolvable,
                           match="could not be resolved to a fixpoint") as exc:
            v2._current_entity_priors(
                sdk, rows, {"obj-good": "Object", "obj-c0": "Object"})
        assert [r["id"] for r in exc.value.folded] == ["obj-good"], exc.value
        assert exc.value.unresolved == ["obj-c0"]
        # The bad row FIRST must not cost the good row after it: the refusal is
        # collected, not raised mid-loop (a lost prior reads as measured absence).
        with pytest.raises(v2._PriorFoldUnresolvable) as exc2:
            v2._current_entity_priors(
                sdk, list(reversed(rows)),
                {"obj-good": "Object", "obj-c0": "Object"})
        assert [r["id"] for r in exc2.value.folded] == ["obj-good"], exc2.value
        assert exc2.value.unresolved == ["obj-c0"]

    def test_a_prior_set_read_failure_withholds_every_row_by_name(
            self, sdk_factory, monkeypatch):
        """A read that fails BEFORE any hop resolved names its withheld population.

        `_entity_facts` raising carries no per-row payload, so the arm would
        discard every prior row and name NONE — the candidate set empties, D3 is
        skipped, `resolution_held` stays `[]` and the run CREATES the mention the
        FTS read had just found.
        """
        sdk = sdk_factory()

        def _boom(*_a, **_kw):
            raise RuntimeError("graph gone")

        monkeypatch.setattr(v2, "_entity_facts", _boom)
        monkeypatch.setattr(v2, "_is_searchable_backend",
                            lambda mode, sdk=None: True)
        monkeypatch.setattr(
            v2, "_fts_rows",
            lambda *a, **kw: [{"id": "obj-acme", "name": "Acme",
                               "kind": "core:org"}])
        search = v2.search_graph(sdk, {"entities": [{"name": "Acme"}]},
                                 "the story", max_queries=15, limit=3)
        assert search["degraded"] is False, search
        assert search["entities"] == [], search
        assert search.get("entities_unresolved") == ["Acme"], search
        # …and a healthy lookup never takes this arm. The stubs stay in place:
        # `undo()` would also drop `_fts_rows`, so the second call would query the
        # real graph (empty prior set on the docker lane) and the assertion would
        # prove nothing about the naming arm — and on the embedded carve-out lane
        # it would also drop `_is_searchable_backend`, where `search_graph`
        # early-returns `degraded: True` before the fold is reached at all. Either
        # way the control must keep its own fixtures.
        monkeypatch.setattr(v2, "_entity_facts", lambda *a, **kw: {})
        ok = v2.search_graph(sdk, {"entities": [{"name": "Acme"}]},
                             "the story", max_queries=15, limit=3)
        assert ok["degraded"] is False, ok
        assert "entities_unresolved" not in ok, ok

    def test_a_dangling_resolved_from_is_cannot_answer_not_a_pre_hop_row(
            self, sdk_factory):
        """A retired pointer whose target was DELETED must not re-emit the carrier.

        `delete_entity` leaves `resolved_from` behind, so the walk hops and then
        finds nothing on the label. Emitting the original row there would be the
        pre-hop carrier — S4 renders it as an EXISTING ENTITY and
        `link_before_create` records `found: True … existing <carrier>`.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-orphan", "the team")
        sdk._get_proj().g.query(
            "MATCH (n:Object {id:'obj-orphan'}) SET n.resolved_from = 'obj-gone'")
        with pytest.raises(v2._PriorFoldUnresolvable, match="pre-hop row"):
            v2._current_entity_priors(
                sdk, [{"id": "obj-orphan", "name": "the team", "kind": ""}],
                {"obj-orphan": "Object"})

    def test_the_folded_row_s_aliases_do_not_depend_on_row_order(
            self, sdk_factory):
        """Which row reaches the fold first is FTS order — the SPELLINGS must not be.

        `seen` used to drop a row that folded onto an already-emitted id, taking
        that row's surface spelling with it. Measured: the same graph resolved a
        re-mention in one row order and CREATED A DUPLICATE in the other.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-carrier", "the team")
        _create_object(sdk, "obj-survivor", "Acme Holdings")
        apply_entity_merge(sdk, "obj-carrier", "obj-survivor",
                           method="exact", similarity=1.0)
        rows = [{"id": "obj-carrier", "name": "the team", "kind": "core:plan"},
                {"id": "obj-survivor", "name": "Acme Holdings",
                 "kind": "core:plan"}]
        labels = {"obj-carrier": "Object", "obj-survivor": "Object"}
        first = v2._current_entity_priors(sdk, rows, labels)
        second = v2._current_entity_priors(sdk, list(reversed(rows)), labels)
        assert len(first) == len(second) == 1, (first, second)
        assert first[0]["id"] == second[0]["id"] == "obj-survivor"
        # The spelling that matched the carrier survives in BOTH orders.
        assert set(first[0]["aliases"]) == set(second[0]["aliases"]), (
            first, second)
        assert "team" in first[0]["aliases"], first
        assert "team" in second[0]["aliases"], second

    def test_the_fold_does_not_make_a_row_its_own_alias(self, sdk_factory):
        """The folded row's OWN name must not become an alias.

        `aliases[]` is the merge's record; the row's own spelling is not one.
        Turning it into an alias made EVERY prior row match itself on the
        kind-agnostic rung, phase 1 reported `mode: "alias"`, and all three
        SPELLING vetoes stood down — `plan "Acme"` bound onto `org "Acme"` with
        no hold and no warning (the two lanes' halves disagreeing).
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-org", "Acme", kind="core:org")
        out = v2._current_entity_priors(
            sdk, [{"id": "obj-org", "name": "Acme", "kind": "core:org"}],
            {"obj-org": "Object"})
        assert out[0]["aliases"] == [], out
        hit, mode = v2._find_existing_entity(out, "Acme", "core:plan")
        assert hit is None and mode == "none", (hit, mode)

    def test_the_carrier_s_own_aliases_survive_the_fold(self, sdk_factory):
        """A spelling that lives ONLY on the retired carrier must survive.

        `_absorb_spellings` was fed the FIXPOINT's fact only, so the carrier's
        own `aliases[]` — spellings the group folded before the forward union
        shipped, or ones that came from `canonical_name` — were read by
        `_entity_facts` and then discarded. A re-mention of such a spelling then
        found nothing in phase 1 and the run created a duplicate.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-b", "Beta Holdings",
                       resolved_from="obj-c", aliases=["alpha holdings"])
        _create_object(sdk, "obj-c", "Gamma Holdings")
        out = v2._current_entity_priors(
            sdk, [{"id": "obj-b", "name": "Beta Holdings", "kind": "core:org"}],
            {"obj-b": "Object"})
        assert [r["id"] for r in out] == ["obj-c"], out
        assert "alpha holdings" in out[0]["aliases"], out
        hit, mode = v2._find_existing_entity(out, "alpha holdings", "core:org")
        assert (hit["id"], mode) == ("obj-c", "alias"), (hit, mode)

    def test_a_same_name_merge_does_not_alias_the_survivor_with_itself(
            self, sdk_factory):
        """`apply_entity_merge` folds the CANDIDATE's name into the survivor's
        `aliases[]`, so merging two identically-named nodes leaves the survivor
        aliased with its OWN name. `_verdict_facts` must exclude it, or a phase-2
        proposal of "same spelling, different declared kind" reads a recorded
        alias and stands all three SPELLING vetoes down.

        Measured before the fix: phase 1 HELD that pair (`kind_conflict`) while
        phase 2 MERGED it — the same evidence, two answers.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-a", "Acme", kind="core:org")
        _create_object(sdk, "obj-b", "Acme", kind="core:plan")
        apply_entity_merge(sdk, "obj-b", "obj-a", method="exact",
                           similarity=1.0)
        facts = v2._entity_verdict_facts(sdk, [{"id": "obj-a"}])
        assert "acme" in {a.lower() for a in facts["obj-a"]["aliases"]}, facts
        derived = v2._verdict_facts(facts, "obj-a", "Acme")
        assert derived["mention_is_alias"] is False, derived
        assert derived["mention_is_own_name"] is True, derived
        assert verdict.judge(
            {"name": "Acme", "kind": "core:project"},
            {"name": "Acme", "kind": "core:org"}, derived)["band"] == "review"

    def test_a_stored_self_fold_alias_does_not_let_phase_1_bind_another_kind(
            self, sdk_factory):
        """The stored self-fold entry matches; it must not BIND across kinds.

        A merge of two same-fold rows legitimately leaves the survivor's own fold
        in `aliases[]` (`apply_entity_merge` unions it), and the fold keeps a
        STORED entry — so `_find_existing_entity` can answer `mode: "alias"` for a
        mention spelled like the row itself. Phase 1's `mention_is_alias` fact is
        therefore narrowed by the SPELLING, not by the mode: the mention is spelled
        exactly like the target, so the three SPELLING vetoes still run and the
        pair is HELD `kind_conflict` instead of retiring a node.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-a", "Acme", kind="core:org")
        _create_object(sdk, "obj-b", "Acme", kind="core:plan")
        apply_entity_merge(sdk, "obj-b", "obj-a", method="exact",
                           similarity=1.0)
        rows = v2._current_entity_priors(
            sdk, [{"id": "obj-a", "name": "Acme", "kind": "core:org"}],
            {"obj-a": "Object"})
        res = v2.resolve_entities(
            [{"name": "Acme", "kind": "core:project"}],
            {"entities": rows, "degraded": False},
            facts=v2._entity_verdict_facts(sdk, rows))
        assert res["map"] == {}, res
        assert res["new"] == [], res
        assert res["held"][0]["reason"] == v2.HOLD_VETOED, res
        assert verdict.VETO_KIND_CONFLICT in res["held"][0]["vetoes"], res

    def test_a_bare_string_stored_alias_is_normalised_not_dropped(
            self, sdk_factory):
        """`update_entity(aliases="the team")` is reachable; the fold must not
        discard the string (its two sibling readers already normalise it)."""
        sdk = sdk_factory()
        _create_object(sdk, "obj-carrier", "the team")
        _create_object(sdk, "obj-survivor", "Acme Holdings")
        apply_entity_merge(sdk, "obj-carrier", "obj-survivor",
                           method="exact", similarity=1.0)
        sdk._get_proj().g.query(
            "MATCH (n:Object {id:'obj-survivor'}) SET n.aliases = 'The Team'")
        out = v2._current_entity_priors(
            sdk, [{"id": "obj-survivor", "name": "Acme Holdings",
                   "kind": "core:plan"}],
            {"obj-survivor": "Object"})
        assert "team" in out[0]["aliases"], out

    def test_a_re_mention_of_the_merged_variant_resolves_through_the_alias(
            self, sdk_factory, monkeypatch):
        """The fold must keep the SPELLING, not only the id.

        Replacing the carrier's row with the survivor's `name` alone deletes the
        carrier's spelling from the candidate set, so a mention spelled the way
        the merged variant was spelled found nothing in phase 1 — a measured
        ABSENCE (`found: False · no match — created`), the one state §4.4 I1 makes
        license a CREATE. The folded row carries the survivor's aliases (which is
        where `apply_entity_merge` wrote that spelling), so phase 1 answers it
        deterministically, with mode `alias`.
        """
        sdk = sdk_factory()
        _merged_pair(sdk)                       # "the team" -> "Acme Holdings"
        monkeypatch.setattr(v2, "_is_searchable_backend",
                            lambda mode, sdk=None: True)
        monkeypatch.setattr(
            v2, "_fts_rows",
            lambda *a, **kw: [{"id": "obj-carrier", "name": "the team",
                               "kind": "core:plan"}])
        search = v2.search_graph(sdk, {"entities": [{"name": "the team"}]},
                                 "the story", max_queries=15, limit=3)
        assert [r["id"] for r in search["entities"]] == ["obj-survivor"], search
        assert "team" in search["entities"][0]["aliases"], search["entities"]
        res = v2.resolve_entities(
            [{"name": "the team", "kind": "core:plan"}], search)
        assert res["map"]["the team"]["id"] == "obj-survivor", res
        assert res["records"][0]["mode"] == "alias", res["records"]
        assert res["records"][0]["band"] == verdict.BAND_MERGE
        assert res["new"] == [], res

    def test_search_graph_folds_the_set_it_returns(self, sdk_factory, monkeypatch):
        """The wiring, not only the helper: S3's OWN return carries the survivor."""
        sdk = sdk_factory()
        _merged_pair(sdk)
        monkeypatch.setattr(v2, "_is_searchable_backend", lambda mode, sdk=None: True)
        monkeypatch.setattr(
            v2, "_fts_rows",
            lambda *a, **kw: [{"id": "obj-carrier", "name": "the team",
                               "kind": "core:plan"}])
        search = v2.search_graph(sdk, {"entities": [{"name": "the team"}]},
                                 "the story", max_queries=15, limit=3)
        assert [r["id"] for r in search["entities"]] == ["obj-survivor"], search
        assert search["entities"][0]["name"] == "Acme Holdings"


# ── the vocabulary ────────────────────────────────────────────────────────


class TestTheBandVocabulary:
    def test_three_bands_and_link_is_not_one_of_them(self):
        assert verdict.BANDS == ("merge", "review", "new")
        assert "link" not in verdict.BANDS
        # The pointer exists (`aliases[]` on the survivor) but a pointer is not a
        # verdict, and writing `dedup_reviewed='link'` dequeues the row from
        # content review (`sdk.py:28395`) — so it is deliberately absent.
        assert not any(b == "link" for b in verdict.BANDS)

    def test_a_clean_pair_is_a_merge(self):
        out = verdict.judge({"name": "Acme Holdings", "kind": "core:org"},
                            {"name": "Acme Holdings Inc", "kind": "core:org"})
        assert out["band"] == verdict.BAND_MERGE
        assert out["vetoes"] == []

    def test_a_veto_never_licenses_new(self):
        """A contradiction says the two are DIFFERENT; it says nothing about
        absence, and conflating the two is how a precision fix manufactures
        duplicates (§4.4 I1)."""
        out = verdict.judge({"name": "billing v2 ledger", "kind": "core:plan"},
                            {"name": "billing v3 ledger", "kind": "core:plan"})
        assert out["band"] == verdict.BAND_REVIEW
        assert out["band"] != verdict.BAND_NEW


class TestHardVetoes:
    def test_disjoint_identifiers_veto_and_the_fold_does_not(self):
        vetoed = verdict.judge({"name": "billing v2 ledger", "kind": "k"},
                               {"name": "billing v3 ledger", "kind": "k"})
        assert vetoed["vetoes"] == [verdict.VETO_IDENTIFIER_CONFLICT]
        # #8933's class: separator/case variants are the SAME identifier, so the
        # veto must not fire across them — a fold that makes the class measurable
        # must not refuse the merges it enables.
        same = verdict.judge({"name": "ERR-4032 handler", "kind": "k"},
                             {"name": "err4032 handler", "kind": "k"})
        assert same["vetoes"] == []

    def test_an_identifier_on_only_one_side_is_not_a_conflict(self):
        out = verdict.judge({"name": "the ERR-4032 handler", "kind": "k"},
                            {"name": "the error handler", "kind": "k"})
        assert out["vetoes"] == []

    def test_disjoint_dates_veto_and_are_compared_like_with_like(self):
        assert verdict.judge({"name": "the Q3 plan", "kind": "k"},
                             {"name": "the Q4 plan", "kind": "k"})[
                                 "vetoes"] == [verdict.VETO_DATE_CONFLICT]
        assert verdict.judge({"name": "the 2026 plan", "kind": "k"},
                             {"name": "the 2027 plan", "kind": "k"})[
                                 "vetoes"] == [verdict.VETO_DATE_CONFLICT]
        # One side states a year, the other a quarter: nothing is contradicted.
        assert verdict.judge({"name": "the Q3 plan", "kind": "k"},
                             {"name": "the 2026 plan", "kind": "k"})["vetoes"] == []

    def test_a_declared_kind_conflict_vetoes_and_a_default_does_not(self):
        assert verdict.judge({"name": "acme", "kind": "core:org"},
                             {"name": "acme", "kind": "core:person"})[
                                 "vetoes"] == [verdict.VETO_KIND_CONFLICT]
        # `other` is the coalesce default (`entities.py:5086`) — a default must
        # never become evidence.
        assert verdict.judge({"name": "acme", "kind": "core:org"},
                             {"name": "acme", "kind": "other"})["vetoes"] == []
        # ⛔ `unclassified` is the #1695 classify-later SENTINEL: the S2 prompt
        # INSTRUCTS the model to emit it, and `execute_embed` repairs it later — so
        # it reaches the verdict from the raw entity refs meaning "not decided".
        # Treated as a declared value it conflicts with every real kind and vetoes
        # every true merge in classify-later mode (measured before the fix).
        assert verdict.judge({"name": "acme", "kind": "unclassified"},
                             {"name": "acme holdings", "kind": "core:org"})[
                                 "band"] == verdict.BAND_MERGE
        assert verdict.judge({"name": "acme", "kind": "UNCLASSIFIED"},
                             {"name": "acme holdings", "kind": "core:org"})[
                                 "band"] == verdict.BAND_MERGE

    def test_a_hash_reference_is_an_identifier(self):
        """`#11901` is a reference, not a bare number.

        The corpus's dominant issue/PR spelling is a measured variant class in this
        PR's own instrument (`tools/candidate_recall_11901.py`, class `ident`), and
        the token scanner used to skip the `#` and let the digits read as a bare
        number — so `#11901 plan` / `#11905 plan` merged with NO veto.
        """
        assert verdict.judge({"name": "#11901 plan", "kind": "k"},
                             {"name": "#11905 plan", "kind": "k"})["vetoes"] == [
                                 verdict.VETO_IDENTIFIER_CONFLICT]
        # The hash-dropped variant class stays safe: a bare number is not an
        # identifier, so one side is empty and nothing is contradicted.
        assert verdict.judge({"name": "#11901", "kind": "k"},
                             {"name": "11901", "kind": "k"})["vetoes"] == []

    def test_a_year_month_difference_is_reported_as_a_DATE_conflict(self):
        """The band was right and the REASON was wrong — which this module calls
        worse than no record (`_TEMPORAL_TOKENS`'s note)."""
        out = verdict.judge({"name": "2026-11 report", "kind": "k"},
                            {"name": "2026-12 report", "kind": "k"})
        assert out["vetoes"] == [verdict.VETO_DATE_CONFLICT], out
        # …and the SLASH spelling is the same date, not a path: splitting it would
        # delete the `year_month` kind and the skeleton abstraction with it, and
        # the pair would merge with no veto.
        out = verdict.judge({"name": "the 2026/11 report", "kind": "k"},
                            {"name": "the 2026/12 report", "kind": "k"})
        assert out["vetoes"] == [verdict.VETO_DATE_CONFLICT], out
        # Like with like: a month against a bare year contradicts nothing.
        assert verdict.judge({"name": "2026-11 report", "kind": "k"},
                             {"name": "2026 report", "kind": "k"})[
                                 "vetoes"] == []

    def test_a_leading_article_does_not_defeat_the_veto(self):
        """`article-drop` is the corpus's dominant variant class — and the tree's
        own fold (`normalize_entity_name`) treats the article as noise, so keeping
        it in `skeleton` made both vetoes silent exactly where they matter.
        """
        for a, b, code in (
            ("billing v2 ledger", "the billing v3 ledger",
             verdict.VETO_IDENTIFIER_CONFLICT),
            ("ERR-4032 handler", "the ERR-4033 handler",
             verdict.VETO_IDENTIFIER_CONFLICT),
            ("#11901 plan", "the #11905 plan",
             verdict.VETO_IDENTIFIER_CONFLICT),
            ("the Q3 plan", "Q4 plan", verdict.VETO_DATE_CONFLICT),
            ("2026-11 report", "the 2026-12 report",
             verdict.VETO_DATE_CONFLICT),
        ):
            out = verdict.judge({"name": a, "kind": "k"},
                                {"name": b, "kind": "k"})
            assert out["vetoes"] == [code], (a, b, out)

    def test_a_full_date_is_a_DATE_not_an_identifier(self):
        for a, b in (("2026-11-12 weekly report", "2026-12-12 weekly report"),
                     ("2026/11/12 weekly report", "2026/12/12 weekly report")):
            out = verdict.judge({"name": a, "kind": "k"},
                                {"name": b, "kind": "k"})
            assert out["vetoes"] == [verdict.VETO_DATE_CONFLICT], (a, b, out)

    def test_a_year_quarter_compound_is_a_DATE_not_an_identifier(self):
        """`2026-Q3` is one token and it is a date.

        `date_tokens` already computed the right `year_quarter` pair while the
        identifier scanner claimed it, so the band was right and the recorded
        REASON named a rule that had not fired.
        """
        for a, b in (("2026-Q3 report", "2026-Q4 report"),
                     ("Q3-2026 report", "Q4-2026 report")):
            out = verdict.judge({"name": a, "kind": "k"},
                                {"name": b, "kind": "k"})
            assert out["vetoes"] == [verdict.VETO_DATE_CONFLICT], (a, b, out)
        # A different SPELLING of the same quarter contradicts nothing — including
        # case, and including month-vs-quarter, which are different KINDS.
        assert verdict.judge({"name": "Q3-2026 plan", "kind": "k"},
                             {"name": "Q3 2026 plan", "kind": "k"})[
                                 "vetoes"] == []
        assert verdict.judge({"name": "the 2026-Q4 plan", "kind": "k"},
                             {"name": "the 2026-q4 plan", "kind": "k"})[
                                 "vetoes"] == []
        assert verdict.judge({"name": "the 2026-11 report", "kind": "k"},
                             {"name": "the 2026/Q4 report", "kind": "k"})[
                                 "vetoes"] == []

    def test_a_full_date_and_a_bare_month_must_agree_on_the_month(self):
        """Different KINDS never met, so a contradicting month MERGED (round 3).

        `2026-11-12` and `2026-12` state the same kind of thing — a month — but
        under different keys (`date` / `year_month`), and the per-kind comparison
        looked at neither. The band was `merge`: the expensive direction, a retired
        node, for a month the candidate explicitly contradicts. What must agree is
        the dimension a kind IMPLIES; a month that DOES agree still states less and
        still contradicts nothing.
        """
        for a, b in (("2026-11-12 weekly report", "2026-12 weekly report"),
                     ("2026-12 weekly report", "2026-11-12 weekly report"),
                     ("december report", "the 2026-11 report")):
            out = verdict.judge({"name": a, "kind": "k"},
                                {"name": b, "kind": "k"})
            assert out["vetoes"] == [verdict.VETO_DATE_CONFLICT], (a, b, out)
            assert out["band"] == verdict.BAND_REVIEW, (a, b, out)
        # Containment: the implied month and year AGREE, so nothing is contradicted.
        for a, b in (("2026-11-12 report", "2026-11 report"),
                     ("december report", "2026-12 report")):
            assert verdict.judge({"name": a, "kind": "k"},
                                 {"name": b, "kind": "k"})["vetoes"] == [], (a, b)
        # …and a quarter still states LESS than a month, so `2026-Q4` against
        # `2026-11` is not a contradiction (the like-with-like rule the quarter
        # test pins): only a stated month makes a month claim.
        assert verdict.judge({"name": "the 2026-11 report", "kind": "k"},
                             {"name": "the 2026/Q4 report", "kind": "k"})[
                                 "vetoes"] == []

    def test_a_zero_padded_date_is_the_same_value(self):
        """`2026/1` and `2026/01` are ONE kind by the acceptance pattern
        (`0?[1-9]`), so they cannot be two VALUES.

        Comparing the emission-time spellings vetoed a genuine same-value pair, and
        a veto on a real merge is not free: the mention is HELD, and an entity hold
        is not carried forward, so it is dropped on every run.
        """
        for a, b in (("2026/1 report", "2026/01 report"),
                     ("2026-1-5/x.md", "2026-01-05/x.md"),
                     ("docs/2026/1/x.md", "docs/2026/01/x.md")):
            out = verdict.judge({"name": a, "kind": "k"},
                                {"name": b, "kind": "k"})
            assert out["vetoes"] == [], (a, b, out)
        # …and a genuine disagreement is still one, padding or not.
        assert verdict.judge({"name": "2026/1 report", "kind": "k"},
                             {"name": "2026/02 report", "kind": "k"})[
                                 "vetoes"] == [verdict.VETO_DATE_CONFLICT]

    def test_graph_facts_are_their_own_vetoes(self):
        mention = {"name": "the team", "kind": "k"}
        cand = {"name": "Acme Holdings", "kind": "k"}
        assert verdict.judge(mention, cand, {"retired": True})["vetoes"] == [
            verdict.VETO_TARGET_RETIRED]
        assert verdict.judge(mention, cand, {"dependents": 1})["vetoes"] == [
            verdict.VETO_GROUP_JOIN]
        assert verdict.judge(mention, cand, {"suppressed": True})["vetoes"] == [
            verdict.VETO_TARGET_SUPPRESSED]
        assert verdict.judge(mention, cand, {"dependents": 0})["band"] == "merge"

    def test_a_group_join_stands_down_when_the_alias_proves_the_spelling(self):
        """M-4 RE-VERIFIES a group join; it must not refuse the case the tree has
        already decided.

        `apply_entity_merge` writes the candidate's folded spelling into the
        survivor's `aliases[]`, and the by-name resolver reads `$k IN n.aliases`
        AS a resolution (`entity_resolver.py:611`) — so this spelling's membership
        is RECORDED, not inferred, and no group-level comparison is being skipped.
        Refusing it is not merely conservative: an ENTITY hold is not carried
        forward (`extractor_v2.execute_embed`, the `"ENTITY hold(s) are NOT carried forward"` branch of `execute_embed`), so the mention is dropped on
        every run for the lifetime of the merge.
        """
        mention = {"name": "the team", "kind": "k"}
        cand = {"name": "Acme Holdings", "kind": "k"}
        assert verdict.judge(mention, cand, {"dependents": 2})["vetoes"] == [
            verdict.VETO_GROUP_JOIN]
        assert verdict.judge(mention, cand, {"dependents": 2,
                                            "mention_is_alias": True})[
            "band"] == verdict.BAND_MERGE

    def test_the_veto_record_is_ordered_and_carries_a_sentence_each(self):
        mention = {"name": "billing v2 ledger Q3", "kind": "core:plan"}
        cand = {"name": "billing v3 ledger Q4", "kind": "core:person"}
        out = verdict.judge(mention, cand, {"retired": True, "dependents": 2})
        assert out["vetoes"] == [v for v in verdict.VETO_CODES
                                 if v in out["vetoes"]]
        assert len(out["vetoes"]) == len(out["reasons"])
        assert all(isinstance(s, str) and s for s in out["reasons"])


class TestClosureReverification:
    """M-4: `A matches B` + `B matches C` is not a verdict on `A`/`C`.

    The VETO itself lives in `hard_vetoes` (`target_retired` / `group_join` over
    `facts`), which is the one implementation on the path; a second, mention-blind
    copy (`closure_vetoes`) was deleted rather than left as a divergent twin. What
    remains here is the measurement helper the invariant is checked with.
    """

    def test_chain_length_is_cycle_guarded(self):
        assert verdict.chain_length("a", [("a", "b"), ("b", "c")]) == 2
        # A cycle has NO fixpoint: `-1`, not a hop count, so a caller reading this
        # as a bound cannot be told "1" about a record that is corrupt.
        assert verdict.chain_length("a", [("a", "b"), ("b", "a")]) == -1
        assert verdict.chain_length("a", []) == 0
        # A LIVE node read from the graph carries `resolved_from = None`, and that
        # must not count as a hop (a graph-wide read would otherwise report every
        # live node as a 2-chain).
        assert verdict.chain_length("a", [("a", None), ("b", None)]) == 0

    def test_the_merge_verb_cannot_create_a_chain(self, sdk_factory):
        """The closure guard's positive half, on a real graph.

        Merging onto a survivor that is ITSELF retired would write
        `candidate -> survivor -> fixpoint`, a second hop the reviewer never saw
        that `follow_resolved_from` then collapses silently. The verb hops the
        survivor first, so no chain can be created — the invariant the verdict's
        `dependents >= 1` reading depends on.
        """
        sdk = sdk_factory()
        _merged_pair(sdk)                      # carrier -> obj-survivor
        _create_object(sdk, "obj-third", "Acme Holdings Ltd")
        result = apply_entity_merge(sdk, "obj-third", "obj-carrier",
                                    method="exact", similarity=1.0)
        assert result["survivor_id"] == "obj-survivor", result
        assert result.get("survivor_hopped") is True
        rows = sdk._get_proj().g.query(
            "MATCH (n:Object) WHERE n.id IN ['obj-carrier','obj-third'] "
            "RETURN n.id, n.resolved_from").result_set
        # Both point STRAIGHT at the fixpoint — a chain of length 1, never 2.
        assert {str(r[1]) for r in rows} == {"obj-survivor"}, rows

    def test_a_second_group_merge_repoints_the_members_and_keeps_their_spellings(
            self, sdk_factory):
        """The CANDIDATE side of the invariant — the leg that was missing.

        A group survivor is a perfectly eligible CANDIDATE (`scan_entities` keeps
        live nodes), so `N0 -> N1` followed by `N1 -> N2` wrote `N0 -> N1 -> N2`
        (measured length 3 after one more): hopping only the SURVIVOR cannot stop
        it. Two things broke with it — the closure invariant `dependents >= 1`
        relies on, and the alias record, which stayed stranded on the retired
        `N1`, so `entity_verdict`'s alias escape stopped answering for `the team`.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-a", "the team")
        _create_object(sdk, "obj-b", "Acme Holdings")
        _create_object(sdk, "obj-c", "Acme Holdings Ltd")
        apply_entity_merge(sdk, "obj-a", "obj-b", method="exact", similarity=1.0)
        result = apply_entity_merge(sdk, "obj-b", "obj-c",
                                    method="exact", similarity=1.0)
        assert result["survivor_id"] == "obj-c", result
        assert result.get("dependents_repointed") == 1, result
        graph = sdk._get_proj().g
        rows = graph.query(
            "MATCH (n:Object) WHERE n.id IN ['obj-a','obj-b','obj-c'] "
            "RETURN n.id, n.resolved_from").result_set
        edges = {str(r[0]): (str(r[1]) if r[1] is not None else None)
                 for r in rows}
        # Every edge is ONE hop deep, onto the same final survivor.
        assert edges == {"obj-a": "obj-c", "obj-b": "obj-c", "obj-c": None}, edges
        hops = [(a, b) for a, b in edges.items() if b]
        assert verdict.chain_length("obj-a", hops) == 1
        assert verdict.chain_length("obj-b", hops) == 1
        aliases = graph.query("MATCH (n:Object {id:'obj-c'}) RETURN n.aliases") \
            .result_set
        stored = {str(a) for a in (aliases[0][0] or [])}
        assert {"team", "acme holdings"} <= stored, stored
        # …so the alias escape still answers for the group's first spelling.
        facts = v2._entity_verdict_facts(sdk, [{"id": "obj-c"}])
        derived = v2._verdict_facts(facts, "obj-c", "the team")
        assert derived["mention_is_alias"] is True, derived
        assert verdict.judge(
            {"name": "the team", "kind": "core:plan"},
            {"name": "Acme Holdings Ltd", "kind": "core:plan"},
            derived)["band"] == verdict.BAND_MERGE

    def test_a_cyclic_resolved_from_record_is_refused_not_chained(self, sdk_factory):
        """`follow_resolved_from` stops on a cycle, so its "fixpoint" can still be
        retired — writing a hop onto it would create the 2-hop chain the verb
        exists to make impossible."""
        sdk = sdk_factory()
        _create_object(sdk, "obj-n0", "loop zero")
        _create_object(sdk, "obj-n1", "loop one")
        _create_object(sdk, "obj-c", "loop target")
        graph = sdk._get_proj().g
        graph.query("MATCH (n:Object {id:'obj-n0'}) SET n.resolved_from = 'obj-n1'")
        graph.query("MATCH (n:Object {id:'obj-n1'}) SET n.resolved_from = 'obj-n0'")
        with pytest.raises(Exception, match="cyclic resolved_from"):
            apply_entity_merge(sdk, "obj-c", "obj-n0", method="exact",
                               similarity=1.0)

    def test_a_merge_of_an_already_retired_candidate_is_refused(self, sdk_factory):
        """A stale reviewer approval must not write a second hop."""
        sdk = sdk_factory()
        _merged_pair(sdk)
        _create_object(sdk, "obj-third", "Acme Holdings Ltd")
        with pytest.raises(ValueError, match="already retired"):
            apply_entity_merge(sdk, "obj-carrier", "obj-third",
                               method="exact", similarity=1.0)


# ── the verdict as the resolver's gate ───────────────────────────────────


def _search(names, **extra):
    """S3's shape: `{"entities": [{id, name, kind}], "degraded": False}`."""
    return {"entities": [{"id": f"obj-{i}", "name": n, "kind": k}
                         for i, (n, k) in enumerate(names)],
            "degraded": False, **extra}


class _Model:
    """A phase-2 model double: returns one canned answer, never calls a provider."""

    def __init__(self, payload):
        self.payload = payload

    def __call__(self, *_a, **_kw):
        return self.payload


class TestVetoesAreSilentOnTheGenuineVariantCorpus:
    """The available half of #12296's falsifier, run against `#11901`'s own generator.

    The issue's falsifier asks whether the bands are materially better than
    "always merge the top candidate" — which needs a hand-labelled gold set and a
    model, neither available here. What IS available and is the direction that
    matters first: the vetoes must not refuse the variant classes `#11901`
    measured, because those are the MERGES we want. A veto that fires on
    `tortoise/sdk.py` → `sdk.py` buys precision by re-opening the recall defect
    the epic exists to close.

    The variant list is the instrument's (`tools/candidate_recall_11901.py::
    variants`), not a fixture written to pass: same classes, same shapes.
    """

    def _variants(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "candidate_recall_11901",
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "tools", "candidate_recall_11901.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.variants

    @pytest.mark.parametrize("name,cls", [
        ("the owner", "definite"),
        ("the play doc", "definite"),
        ("release-notes", "definite"),
        ("reconcile-ledger", "definite"),
        ("the Q3 plan", "definite"),
        ("#11901", "ident"),
        ("hosts.yml", "path"),
        ("tortoise/sdk.py", "path"),
        ("tortoise/extractor_v2.py", "path"),
        ("test_12047_entity_resolution.py", "path"),
        ("docs/research/2026-11-12-12186-search-inventory/research-brief.md",
         "path"),
    ])
    def test_no_veto_fires_on_a_measured_variant_class(self, name, cls):
        variants = self._variants()
        for variant_cls, surface in variants(name, cls):
            out = verdict.judge({"name": surface, "kind": "core:plan"},
                                {"name": name, "kind": "core:plan"})
            assert out["vetoes"] == [], (variant_cls, surface, name, out)

    def test_two_different_paths_are_still_vetoed(self):
        """The converse of the corpus test — and the reason the locator rule
        splits a path into COMPONENTS.

        Dropping a path token wholesale silenced both vetoes for every pair of
        paths (`tortoise/extractor_v2.py` vs `tortoise/extractor_v3.py` merged); a
        silence-only corpus test cannot tell that from success. (The directory
        components must MATCH: `.../extractor_v3.py` is the `basename-only` class
        and stays silent by design.)
        """
        for a, b, code in (
            ("tortoise/extractor_v2.py", "tortoise/extractor_v3.py",
             verdict.VETO_IDENTIFIER_CONFLICT),
            ("docs/v1/notes.md", "docs/v2/notes.md",
             verdict.VETO_IDENTIFIER_CONFLICT),
            ("docs/2026-11/report.md", "docs/2026-12/report.md",
             verdict.VETO_DATE_CONFLICT),
            # …and the SLASH date inside a path: split into `2026` + `11` the
            # `year_month` kind vanishes and the peeled numbers make the
            # skeletons DIFFER, which kills both vetoes.
            ("blog/2026/11/post.md", "blog/2026/12/post.md",
             verdict.VETO_DATE_CONFLICT),
        ):
            out = verdict.judge({"name": a, "kind": "k"},
                                {"name": b, "kind": "k"})
            assert out["vetoes"] == [code], (a, b, out)

    def test_the_dated_path_class_is_the_case_that_needs_the_skeleton(self):
        """`basename-only` on a path carrying a DATE would otherwise read as a
        conflict: the stem `2026-11-12-12186-...` versus the basename. Pinned as its
        own case because it is the reason `skeleton` exists."""
        long = "docs/research/2026-11-12-12186-search-inventory/research-brief.md"
        assert verdict.judge({"name": "research-brief.md", "kind": "k"},
                             {"name": long, "kind": "k"})["vetoes"] == []


class TestTheResolverBands:
    def test_a_vetoed_proposal_is_held_neither_resolved_nor_new(self, monkeypatch):
        monkeypatch.setattr(
            v2, "_complete",
            lambda *a, **kw: '{"resolutions": [{"name": "billing v2 ledger", '
                             '"resolves_to": "obj-0"}], "new": []}')
        res = v2.resolve_entities(
            [{"name": "billing v2 ledger", "kind": "core:plan"}],
            _search([("billing v3 ledger", "core:plan")]),
            model=object())
        assert res["map"] == {}
        assert res["new"] == []
        assert [h["name"] for h in res["held"]] == ["billing v2 ledger"]
        assert res["held"][0]["reason"] == v2.HOLD_VETOED
        assert res["held"][0]["vetoes"] == [verdict.VETO_IDENTIFIER_CONFLICT]

    def test_a_clean_proposal_records_the_band_it_reached(self, monkeypatch):
        monkeypatch.setattr(
            v2, "_complete",
            lambda *a, **kw: '{"resolutions": [{"name": "Acme", '
                             '"resolves_to": "obj-0"}], "new": []}')
        res = v2.resolve_entities(
            [{"name": "Acme", "kind": "core:org"}],
            _search([("Acme Holdings", "core:org")]),
            model=object())
        assert res["map"]["Acme"]["id"] == "obj-0"
        assert res["records"][0]["band"] == verdict.BAND_MERGE
        assert res["records"][0]["mode"] == "llm"

    def test_an_exact_match_on_a_RETIRED_candidate_is_held(self):
        """D-1's second door: a `search` dict built by another caller.

        The S3 guard folds the carrier upstream, but a replayed run, a test or
        `_index_search` can hand the resolver a table with the carrier in it. An
        exactly-equal spelling is the strongest evidence the tree has — and it is
        still wrong when the target is a node the merge retired.
        """
        res = v2.resolve_entities(
            [{"name": "the team", "kind": "core:plan"}],
            _search([("the team", "core:plan")]),
            facts={"obj-0": {"retired": True}})
        assert res["map"] == {}
        assert [h["reason"] for h in res["held"]] == [v2.HOLD_VETOED]
        assert res["held"][0]["vetoes"] == [verdict.VETO_TARGET_RETIRED]

    def test_a_group_join_does_not_block_an_exact_re_mention(self):
        """`dependents >= 1` refuses an INFERRED membership, never an exact
        spelling: the merge queue's own rule lets an exact re-mention bind
        (`_pair_reviewed`), and refusing it would hold every mention of every
        merged entity."""
        res = v2.resolve_entities(
            [{"name": "Acme Holdings", "kind": "core:org"}],
            _search([("Acme Holdings", "core:org")]),
            facts={"obj-0": {"retired": False, "dependents": 3}})
        assert res["map"]["Acme Holdings"]["id"] == "obj-0"
        assert res["held"] == []

    def test_no_facts_leaves_the_name_and_kind_vetoes_running(self, monkeypatch):
        """An offline caller keeps the deterministic rules — the fact-dependent
        vetoes are simply not reachable, and no default is invented for them."""
        monkeypatch.setattr(
            v2, "_complete",
            lambda *a, **kw: '{"resolutions": [{"name": "the Q3 plan", '
                             '"resolves_to": "obj-0"}], "new": []}')
        res = v2.resolve_entities(
            [{"name": "the Q3 plan", "kind": "core:plan"}],
            _search([("the Q4 plan", "core:plan")]),
            model=object())
        assert res["held"][0]["reason"] == v2.HOLD_VETOED

    def test_the_held_vocabulary_is_published(self):
        assert v2.HOLD_VETOED in v2.HOLD_REASONS
        assert len(set(v2.HOLD_REASONS)) == len(v2.HOLD_REASONS)

    def test_a_mention_spelled_exactly_like_the_target_is_not_a_group_inference(
            self, monkeypatch):
        """`group_join` must not fire on the candidate's OWN name.

        Phase 1's name rungs are kind-gated, so a mention whose kind is unstated
        (`""`/`other`/`unclassified`) falls to phase 2 — where the escape used to
        look only at `aliases[]`, so it refused a spelling that IS the survivor's
        name and recorded "no alias of the candidate carries this spelling" about
        the candidate's own name. Nothing is inferred there.
        """
        monkeypatch.setattr(
            v2, "_complete",
            lambda *a, **kw: '{"resolutions": [{"name": "Acme Holdings", '
                             '"resolves_to": "obj-0"}], "new": []}')
        facts = {"obj-0": {"retired": False, "dependents": 3,
                           "suppressed": False, "name": "Acme Holdings",
                           "aliases": ["team"]}}
        derived = v2._verdict_facts(facts, "obj-0", "Acme Holdings")
        # The own-name fact stands `group_join` down; it is NOT an alias record,
        # so the three SPELLING vetoes keep running (see the
        # same-spelling/different-kind case below).
        assert derived["mention_is_own_name"] is True, derived
        assert derived["mention_is_alias"] is False, derived
        for kind in ("", "other"):
            res = v2.resolve_entities(
                [{"name": "Acme Holdings", "kind": kind}],
                {"entities": [{"id": "obj-0", "name": "Acme Holdings",
                               "kind": "core:org"}], "degraded": False},
                model=object(), facts=facts)
            assert res["map"]["Acme Holdings"]["id"] == "obj-0", (kind, res)
            assert res["held"] == [], (kind, res)
            assert res["new"] == [], (kind, res)

    def test_a_repeat_mention_of_a_folded_alias_merges_instead_of_being_lost(
            self, sdk_factory, monkeypatch):
        """The case `group_join` must NOT refuse, end to end on a real graph.

        After `the team → Acme Holdings` the survivor's `aliases[]` holds the
        folded `team`, so phase 2's proposal to bind to it carries the tree's own
        record of the decision. Before the alias escape this was HELD — and an
        entity hold is not carried forward, so the mention was dropped on every
        run, for the lifetime of the merge.
        """
        sdk = sdk_factory()
        _merged_pair(sdk)
        facts = v2._entity_verdict_facts(sdk, [{"id": "obj-survivor"}])
        assert facts["obj-survivor"]["dependents"] == 1, facts
        monkeypatch.setattr(
            v2, "_complete",
            lambda *a, **kw: '{"resolutions": [{"name": "the team", '
                             '"resolves_to": "obj-survivor"}], "new": []}')
        res = v2.resolve_entities(
            [{"name": "the team", "kind": "core:plan"}],
            {"entities": [{"id": "obj-survivor", "name": "Acme Holdings",
                           "kind": "core:plan"}], "degraded": False},
            model=object(), facts=facts)
        assert res["map"].get("the team", {}).get("id") == "obj-survivor", res
        assert res["held"] == [], res
        assert res["records"][0]["band"] == verdict.BAND_MERGE

    def test_a_re_mention_of_a_folded_alias_outranks_an_identifier_veto(self):
        """The tree's own merge RECORD beats a class-of-spelling rule (round 3).

        `apply_entity_merge` writes `aliases[]` only after a reviewer approved the
        merge, so `billing v2 ledger` and `billing v3 ledger` are one entity BY
        RECORD. Phase 1's alias path still passed only `{"retired": …}` to the
        vetoes, so a re-mention of the v2 spelling was HELD `identifier_conflict`
        — and an entity hold is not carried forward, so it was dropped on every
        run, for the life of the merge. The kind-agnostic alias rung of
        `_find_existing_entity` exists for exactly this pair, so gating the bind on
        the spelling made that rung self-defeating.
        """
        res = v2.resolve_entities(
            [{"name": "billing v2 ledger", "kind": "core:plan"}],
            {"entities": [{"id": "obj-survivor", "name": "billing v3 ledger",
                           "kind": "core:plan",
                           "aliases": ["billing v2 ledger"]}],
             "degraded": False})
        assert res["map"]["billing v2 ledger"]["id"] == "obj-survivor", res
        assert res["records"][0]["mode"] == "alias", res
        assert res["held"] == [], res

    def test_a_folding_rival_does_not_make_a_supersede_ref_ambiguous(
            self, sdk_factory):
        """NAME first, fold/alias only as the FALLBACK — the ladder
        `_find_existing_entity` uses.

        In one match list, a rival row that merely folds or aliases to the ref made
        the set ambiguous, and `_resolve_superseded` returned None — so a
        supersession that previously landed was DROPPED and the entity that should
        be retired stayed live. Nothing about the ref's own spelling had changed.
        """
        sdk = sdk_factory()
        _merged_pair(sdk)                       # "the team" -> "Acme Holdings"
        _create_object(sdk, "obj-live", "The Team")
        folded = v2._current_entity_priors(
            sdk, [{"id": "obj-carrier", "name": "the team", "kind": "core:plan"},
                  {"id": "obj-live", "name": "The Team", "kind": "core:plan"}],
            {"obj-carrier": "Object", "obj-live": "Object"})
        hit = v2._resolve_superseded("The Team", {"entities": folded})
        assert hit is not None and hit["id"] == "obj-live", (hit, folded)

    def test_a_withheld_spelling_is_held_even_when_the_resolver_raises(self):
        """The hold must not be gated on `resolve_entities` returning.

        The withheld-name seeding lived INSIDE the resolver's `try`, so a raising
        resolver left `resolution_held == []` and `execute_embed` created every
        spelling the fold had refused to resolve — the duplicate the fold exists
        to prevent.
        """
        from tortoise import extractor_v2 as _v2

        class _Boom(Exception):
            pass

        def _raise(*_a, **_kw):
            raise _Boom("resolution blew up")

        embed = {"entities": [{"name": "the team", "kind": "core:plan"}],
                 "events": [], "points": [], "operators": [],
                 "chain_notes": [], "link_before_create": []}
        empty_gaps = {"entities": [], "events": [], "points": [],
                      "operators": [], "chain_notes": [],
                      "link_before_create": []}

        def responder(system, user):
            if "STORY SUMMARIZER" in system:
                return "the team shipped."
            if "GRAPH MAPPER" in system:
                return json.dumps(embed)
            if "GAP REVIEWER" in system:
                return json.dumps(empty_gaps)
            raise AssertionError(f"unexpected system prompt: {system[:50]}")

        class _M:
            def complete(self, *, system: str, user: str):
                return responder(system, user)

        import pytest as _pytest
        with _pytest.MonkeyPatch.context() as mp:
            mp.setattr(_v2, "resolve_entities", _raise)
            mp.setattr(_v2, "search_graph",
                       lambda sdk, embed_list, story, **kw: {
                           "entities": [], "points": [], "events": [],
                           "degraded": False,
                           # two spellings of ONE fold: the hold is per fold, so a
                           # fold-equal duplicate must not become a second hold
                           # (the failure arm de-dupes on `_norm` like the other).
                           "entities_unresolved": ["the team", "The Team"]})
            out = _v2.extract_session_v2(
                _M(), [{"role": "user", "content": "the team shipped."}],
                session_id="s1")
        assert [h["name"] for h in out.get("resolution_held") or []] == [
            "the team"], out.get("resolution_held")
        assert [e["name"] for e in out["payload"]["entities"]] == [], (
            out["payload"]["entities"])

    def test_a_different_kind_name_hit_does_not_block_the_alias_fallback(
            self, sdk_factory):
        """Kind belongs to EACH rung (round-26 review, P2).

        Applied to the merged result, a same-spelling row of a DIFFERENT kind
        emptied the name rung's survivors and the fold/alias fallback was never
        consulted — so `supersedes: "The Team"` resolved to nothing while a
        same-kind row carried that spelling as an alias, and the supersession was
        DROPPED (the entity that should be retired stayed live). `_find_existing_entity`
        tests kind per rung for exactly this reason (its final alias rung excepted,
        #11653).
        """
        sdk = sdk_factory()
        _merged_pair(sdk)                       # "the team" -> "Acme Holdings"
        _create_object(sdk, "obj-other", "The Team", kind="core:project")
        folded = v2._current_entity_priors(
            sdk, [{"id": "obj-carrier", "name": "the team", "kind": "core:plan"},
                  {"id": "obj-other", "name": "The Team", "kind": "core:project"}],
            {"obj-carrier": "Object", "obj-other": "Object"})
        hit = v2._resolve_superseded("The Team", {"entities": folded},
                                    kind="core:plan")
        assert hit is not None and hit["id"] == "obj-survivor", (hit, folded)
        # …and a same-KIND name tie is still an ambiguity, never a guess
        tie = [{"id": "n1", "name": "The Team", "kind": "core:plan"},
               {"id": "n2", "name": "the team", "kind": "core:plan"}]
        assert v2._resolve_superseded("The Team", {"entities": tie},
                                     kind="core:plan") is None, tie

    def test_a_folded_name_row_beats_an_alias_rival(self, sdk_factory):
        """THREE rungs, each complete before the next (round-27 review, P2).

        A folded-name row and an alias-bearing rival of the same kind were one
        match list, so the set was ambiguous and `_resolve_superseded` returned
        `None` — the supersession was DROPPED (the entity that should be retired
        stayed live) even though a NAME row answered the ref by fold.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-named", "The Team", kind="core:plan")
        _create_object(sdk, "obj-rival", "Other", kind="core:plan")
        entities = [{"id": "obj-named", "name": "The Team", "kind": "core:plan"},
                    {"id": "obj-rival", "name": "Other", "kind": "core:plan",
                     "aliases": ["team"]}]
        hit = v2._resolve_superseded("Team", {"entities": entities},
                                    kind="core:plan")
        assert hit is not None and hit["id"] == "obj-named", hit
        # …and the alias rung is still reached when no NAME row answers
        alias_only = v2._resolve_superseded(
            "Team", {"entities": [entities[1]]}, kind="core:plan")
        assert alias_only is not None and alias_only["id"] == "obj-rival", alias_only

    def test_a_supersedes_ref_spelled_as_the_merged_variant_still_resolves(
            self, sdk_factory):
        """The fold replaces the carrier's row, so its SPELLING lives in `aliases[]`
        — and `_resolve_superseded` was name-only, so the supersession was DROPPED
        (the entity that should be retired stayed live) while warning that it had
        been "recorded without a graph id".
        """
        sdk = sdk_factory()
        _merged_pair(sdk)
        monkeypatch_free = v2._current_entity_priors(
            sdk, [{"id": "obj-carrier", "name": "the team", "kind": "core:plan"}],
            {"obj-carrier": "Object"})
        assert [r["id"] for r in monkeypatch_free] == ["obj-survivor"]
        hit = v2._resolve_superseded("the team",
                                     {"entities": monkeypatch_free})
        assert hit is not None and hit["id"] == "obj-survivor", hit

    def test_a_supersede_ref_that_folds_onto_the_entity_itself_is_skipped(
            self, sdk_factory):
        """The self-supersession guard must match what the resolver matched.

        After `the team → Acme Holdings`, `the team` is the survivor's own
        recorded alias; a `supersedes` ref spelled that way resolves to the
        entity itself, and a raw-name-only guard then recorded the entity as
        superseded by its own spelling.
        """
        sdk = sdk_factory()
        _merged_pair(sdk)
        folded = v2._current_entity_priors(
            sdk, [{"id": "obj-carrier", "name": "the team", "kind": "core:plan"}],
            {"obj-carrier": "Object"})
        raw = {"entities": [{"name": "Acme Holdings", "kind": "core:plan",
                             "supersedes": "the team"}], "operators": [],
               "points": [], "events": [], "chain_notes": [],
               "link_before_create": []}
        notes = v2._supersession_records(raw, {"entities": folded})
        assert notes == [], notes

    def test_same_spelling_with_a_different_kind_is_still_a_kind_conflict(
            self, monkeypatch):
        """The OWN-NAME fact must not stand `kind_conflict` down.

        Phase 1's name rungs are kind-gated, so "same spelling, different declared
        kind" is the DOMINANT phase-2 shape. Widening the alias record to include
        the candidate's own name made that pair merge silently — a false merge,
        the expensive direction — with no alias record behind it.
        """
        facts = {"obj-0": {"retired": False, "dependents": 0,
                           "suppressed": False, "name": "Acme",
                           "aliases": []}}
        derived = v2._verdict_facts(facts, "obj-0", "Acme")
        assert derived["mention_is_own_name"] is True, derived
        assert derived["mention_is_alias"] is False, derived
        # The facts map is load-bearing: with `facts={}` the judge sees no alias
        # fact at all and vetoes either way, so a version of this test that passed
        # `facts={}` passed against the bug. And the veto layer itself must agree:
        assert verdict.hard_vetoes(
            {"name": "Acme", "kind": "core:plan"},
            {"name": "Acme", "kind": "core:org"},
            {"mention_is_own_name": True}) == [verdict.VETO_KIND_CONFLICT]
        assert verdict.hard_vetoes(
            {"name": "Acme", "kind": "core:plan"},
            {"name": "Acme", "kind": "core:org"},
            {"mention_is_alias": True}) == []
        monkeypatch.setattr(
            v2, "_complete",
            lambda *a, **kw: '{"resolutions": [{"name": "Acme", '
                             '"resolves_to": "obj-0"}], "new": []}')
        res = v2.resolve_entities(
            [{"name": "Acme", "kind": "core:plan"}],
            {"entities": [{"id": "obj-0", "name": "Acme",
                           "kind": "core:org"}], "degraded": False},
            model=object(), facts=facts)
        assert res["map"] == {}, res
        assert res["new"] == [], res
        assert [h["reason"] for h in res["held"]] == [v2.HOLD_VETOED], res
        assert res["held"][0]["vetoes"] == [verdict.VETO_KIND_CONFLICT], res

    def test_the_facts_reader_and_the_resolver_are_wired_together(
            self, sdk_factory):
        """The two FUNCTIONS compose: a foreign `search` table + the real reader.

        A `search` table built by another caller (a replay, `_index_search`, a
        test) can still carry a merge-retired carrier; feeding the REAL facts
        reader into the resolver is what holds it. This covers the pair — the
        argument at the `extract_session_v2` call site is pinned separately by
        `test_the_orchestrator_passes_the_facts_reader_output_to_the_resolver`.
        """
        sdk = sdk_factory()
        _merged_pair(sdk)
        rows = [{"id": "obj-carrier", "name": "the team",
                 "kind": "core:plan"}]
        res = v2.resolve_entities(
            [{"name": "the team", "kind": "core:plan"}],
            {"entities": rows, "degraded": False},
            facts=v2._entity_verdict_facts(sdk, rows))
        assert res["map"] == {}, res
        assert [h["reason"] for h in res["held"]] == [v2.HOLD_VETOED]
        assert res["held"][0]["vetoes"] == [verdict.VETO_TARGET_RETIRED]

    def test_a_name_match_beats_an_alias_match_and_two_aliases_are_ambiguous(self):
        """Phase 1 must not depend on candidate ORDER.

        Every folded prior row now carries `aliases`, so a live merge survivor
        competes with an exact-name row for the same spelling. One undifferentiated
        "matched" answer plus `[0]` meant the winner was whichever row the FTS
        ranking put first — and the claim was then rewritten onto it, recorded
        `band: merge`. A name hit wins; an alias tie is AMBIGUOUS.
        """
        rows = [
            {"id": "A", "name": "Acme Holdings", "kind": "core:org",
             "aliases": ["team"]},
            {"id": "B", "name": "the team", "kind": "core:org"},
        ]
        hit, mode = v2._find_existing_entity(rows, "the team", "core:org")
        assert (hit["id"], mode) == ("B", "exact"), (hit, mode)
        hit, mode = v2._find_existing_entity(list(reversed(rows)),
                                             "the team", "core:org")
        assert (hit["id"], mode) == ("B", "exact"), (hit, mode)
        # Two DIFFERENT rows claiming the spelling as an alias is not a decision
        # this layer may make.
        rivals = [
            {"id": "A", "name": "Acme Holdings", "kind": "core:org",
             "aliases": ["team"]},
            {"id": "C", "name": "Beta Corp", "kind": "core:org",
             "aliases": ["team"]},
        ]
        assert v2._find_existing_entity(rivals, "the team", "core:org") == (
            None, "ambiguous")
        # ACROSS kind rungs too: an exact-kind ALIAS must not beat a bare-kind
        # exact NAME, or "name hits outrank alias hits" is true only within one
        # kind level — and the pre-PR ladder bound the name row.
        cross = [
            {"id": "obj-A", "name": "Acme Holdings", "kind": "core:org",
             "aliases": ["acme team"]},
            {"id": "obj-B", "name": "Acme Team", "kind": "partner:org"},
        ]
        hit, mode = v2._find_existing_entity(cross, "Acme Team", "core:org")
        assert (hit["id"], mode) == ("obj-B", "bare"), (hit, mode)
        # …and the LAST rung is kind-AGNOSTIC: an alias is the merge's own record
        # that the spelling names that entity, and the kind on the retired variant
        # need not match the survivor's (`other` is the coalesce default, and
        # `approve_merge` merges a kind_mismatch pair on a human verdict). Gating
        # every alias rung on kind made the mention fall through to `new` — the
        # duplicate the fold exists to prevent.
        for kind in ("core:plan", "", "other"):
            rows_any = [{"id": "S", "name": "Acme Holdings", "kind": "core:org",
                         "aliases": ["team"]}]
            hit, mode = v2._find_existing_entity(rows_any, "the team", kind)
            assert (hit["id"], mode) == ("S", "alias"), (kind, hit, mode)
        # …and on the ALIAS path the three SPELLING vetoes stand down: `aliases[]`
        # is written only after a reviewer approved the merge, so it is the tree's
        # OWN record that the two spellings are one entity — and an entity hold is
        # not carried forward, so vetoing here drops every later re-mention of the
        # variant for the life of the merge. The kind-agnostic alias rung just
        # above exists for exactly this pair ("the kind on the retired variant need
        # not match the survivor's"), so gating the bind on kind made the rung
        # self-defeating. Measured before the fix: `billing v2 ledger` merged into
        # `billing v3 ledger`, then a re-mention of the v2 spelling resolved to
        # nothing and was HELD `identifier_conflict`.
        res = v2.resolve_entities(
            [{"name": "the team", "kind": "core:plan"}],
            {"entities": [{"id": "S", "name": "Acme Holdings", "kind": "core:org",
                           "aliases": ["team"]}], "degraded": False})
        assert res["map"]["the team"] == {
            "id": "S", "name": "Acme Holdings", "kind": "core:org"}, res
        assert res["records"][0]["mode"] == "alias", res
        assert res["held"] == [], res
        # ⛔ The CONTROL: the escape is the RECORD, not an amnesty for mismatched
        # kinds — asked at the veto layer. Note the pair below is `the team` vs
        # `Acme Holdings`, which the name rungs cannot match at all (no spelling
        # overlap), so it is `kind_conflict` and nothing else; the same-SPELLING
        # case (`plan` "Acme" vs `org` "Acme") is HELD `kind_conflict`, never a
        # create — `test_same_spelling_with_a_different_kind_is_still_a_kind_conflict`
        # owns that assertion.
        pair = ({"name": "the team", "kind": "core:plan"},
                {"name": "Acme Holdings", "kind": "core:org"})
        assert verdict.hard_vetoes(*pair, {}) == [verdict.VETO_KIND_CONFLICT]
        assert verdict.hard_vetoes(*pair, {"mention_is_alias": True}) == []
        # ⛔ …and the escape is the ALIAS RECORD, not the own-name fact: a mention
        # spelled exactly like a DIFFERENT-kind candidate must keep its veto, or the
        # model's proposal to bind a `plan` "Acme" onto an `org` "Acme" merges with
        # no hold and no record (round-4 review — this was a real regression).
        same = ({"name": "Acme", "kind": "core:plan"},
                {"name": "Acme", "kind": "core:org"})
        assert verdict.hard_vetoes(*same, {"mention_is_own_name": True}) == [
            verdict.VETO_KIND_CONFLICT]

    def test_a_same_spelling_different_kind_proposal_is_still_held(
            self, monkeypatch):
        """The model proposes an `org` "Acme" for a `plan` "Acme": HELD, not merged.

        The two facts are separate on purpose (round-4 review).
        `_verdict_facts` sets `mention_is_own_name` for the candidate's OWN name,
        and folding that into the ALIAS record made `kind_conflict` silent for
        exactly the pair the doc calls two entities: `resolve_entities` mapped a
        plan "Acme" onto an org "Acme" with `band: merge`, `held: []`, and no
        refusal recorded. `mention_is_alias` is `aliases[]`-only, so phase 2 keeps
        the veto.
        """
        monkeypatch.setattr(
            v2, "_complete",
            lambda *a, **kw: '{"resolutions": [{"name": "Acme", '
                             '"resolves_to": "obj-org"}], "new": []}')
        # The facts map is load-bearing here: with no facts at all the judge sees no
        # alias fact and vetoes either way, which is why the first version of this
        # test passed against the bug.
        facts = {"obj-org": {"retired": False, "dependents": 0,
                             "suppressed": False, "name": "Acme",
                             "aliases": []}}
        derived = v2._verdict_facts(facts, "obj-org", "Acme")
        assert derived["mention_is_own_name"] is True, derived
        assert derived["mention_is_alias"] is False, derived
        res = v2.resolve_entities(
            [{"name": "Acme", "kind": "core:plan"}],
            {"entities": [{"id": "obj-org", "name": "Acme",
                           "kind": "core:org"}], "degraded": False},
            model=object(), facts=facts)
        assert res["map"] == {}, res
        assert res["records"] == [], res
        assert res["held"][0]["reason"] == v2.HOLD_VETOED, res
        assert verdict.VETO_KIND_CONFLICT in res["held"][0]["vetoes"], res

    def test_a_folded_row_does_not_alias_itself(self):
        """The FOLD's own-name alias re-opened the same-spelling merge (round 5).

        `_absorb_spellings` unioned `row_name` into `aliases` unconditionally, so
        every folded prior row carried its OWN folded name as an alias. Phase 1's
        kind-agnostic alias rung then matched a mention spelled exactly like a
        DIFFERENT-kind row, reported `mode: "alias"`, and phase 1 passed
        `mention_is_alias=True` — so `kind_conflict` stood down on a "recorded alias"
        that was nothing but the row's own name: a `plan` "Acme" bound to an `org`
        "Acme" with `band: merge`, `held: []` and no refusal. This test goes
        through `_absorb_spellings` on purpose: a HAND-BUILT row without the
        injected alias passes against the bug (that is how it survived round 4).
        """
        folded = {"id": "obj-org", "name": "Acme",
                  "objectKind": "core:org", "aliases": []}
        v2._absorb_spellings(folded, {"id": "obj-org", "name": "Acme"},
                             ("resolved_from", "Acme", "core:org", None))
        res = v2.resolve_entities(
            [{"name": "Acme", "kind": "core:plan"}],
            {"entities": [folded], "degraded": False})
        assert res["map"] == {}, res
        assert res["records"] == [], res
        assert folded["aliases"] == [], folded
        assert v2._find_existing_entity([folded], "Acme", "core:plan") == (
            None, "none"), "a row's own name must not answer as an ALIAS"
        # …and the rung keeps the purpose it was added for: a CARRIER's name still
        # folds into its survivor's aliases, so a re-mention of the variant binds.
        survivor = {"id": "S", "name": "billing v3 ledger",
                    "objectKind": "core:plan", "aliases": []}
        v2._absorb_spellings(survivor, {"id": "S", "name": "billing v3 ledger"},
                             ("resolved_from", "S", "core:plan",
                              ["billing v2 ledger"]))
        assert survivor["aliases"] == ["billing v2 ledger"], survivor
        hit, mode = v2._find_existing_entity([survivor], "billing v2 ledger",
                                             "core:plan")
        assert (hit["id"], mode) == ("S", "alias"), (hit, mode)
        # …and a STORED self-fold is a reviewer's record, not the injection
        # (`apply_entity_merge` unions the candidate's fold unconditionally, so a
        # merge of two same-fold rows leaves it there) — dropping it would delete a
        # decision the tree made. Only the injected row name is skipped.
        stored = {"id": "S2", "name": "Acme, Inc.", "objectKind": "core:org",
                  "aliases": []}
        v2._absorb_spellings(stored, {"id": "S2", "name": "Acme, Inc."},
                             ("resolved_from", "S2", "core:org", ["acme inc"]))
        assert stored["aliases"] == ["acme inc"], stored

    def test_an_unfolded_stored_alias_still_resolves(self):
        """`aliases` is undeclared-but-writable, so the stored side must be folded
        too — otherwise `"The Team"` is a spelling nothing resolves and the mention
        is held-and-dropped, exactly the loss the alias escape exists to prevent.
        """
        rows = [{"id": "A", "name": "Acme Holdings", "kind": "core:org",
                 "aliases": ["The Team"]}]
        hit, mode = v2._find_existing_entity(rows, "the team", "core:org")
        assert (hit["id"], mode) == ("A", "alias"), (hit, mode)
        facts = {"A": {"retired": False, "dependents": 2,
                       "suppressed": False, "aliases": ["The Team"]}}
        derived = v2._verdict_facts(facts, "A", "the team")
        assert derived["mention_is_alias"] is True, derived

    def test_a_withheld_spelling_is_held_rather_than_read_as_absent(
            self, sdk_factory, monkeypatch):
        """A row the fold WITHHELD must not read as measured absence.

        `delete_entity` `DETACH DELETE`s a survivor and leaves every carrier's
        `resolved_from` dangling, so the fold refuses the row — correctly, it will
        not return a pre-hop carrier. But then the name left the candidate set
        un-named: with the fold withholding EVERY row, `search_graph` returned an
        empty `entities`, the D3 pass was skipped outright, `resolution_held` was
        `[]` and the run CREATED the entity. The withheld spelling is carried on
        the PARTIAL exit and HELD by the orchestrator.
        """
        sdk = sdk_factory()
        _create_object(sdk, "obj-orphan", "the team",
                       resolved_from="obj-deleted")
        monkeypatch.setattr(v2, "_is_searchable_backend",
                            lambda mode, sdk=None: True)
        monkeypatch.setattr(
            v2, "_fts_rows",
            lambda *a, **kw: [{"id": "obj-orphan", "name": "the team",
                               "kind": "core:plan"}])
        search = v2.search_graph(sdk, {"entities": [{"name": "the team"}]},
                                 "the story", max_queries=15, limit=3)
        assert search["degraded"] is False, search
        assert search["entities"] == [], search
        assert search.get("entities_unresolved") == ["the team"], search

    def test_the_orchestrator_passes_the_facts_reader_output_to_the_resolver(
            self, monkeypatch):
        """The PRODUCTION call site's `facts=` argument (P2 round 1, unfixed then).

        Nothing else pins it: delete `facts=_entity_verdict_facts(...)` from
        `extract_session_v2` and every other test still passes, because the
        orchestrator suites stub `search_graph` with `sdk=None` (so the reader
        returns `{}` and no veto is reachable). Here the argument's PRESENCE is
        the assertion — its value is covered by the facts-reader tests.

        The extraction harness is `tests/test_11653_s3_hold_not_add.py`'s: a
        model double keyed on the stage prompt, and `search_graph` stubbed.
        """
        embed = {"entities": [{"name": "Acme", "kind": "core:organisation"}],
                 "events": [],
                 "points": [{"content": "Acme signed the deal",
                             "pointKind": "statement",
                             "about_entities": ["Acme"]}],
                 "operators": [], "chain_notes": [],
                 "link_before_create": []}
        empty_gaps = {"entities": [], "events": [], "points": [],
                      "operators": [], "chain_notes": [],
                      "link_before_create": []}

        def responder(system, user):
            if "STORY SUMMARIZER" in system:
                return "Acme signed the deal."
            if "GRAPH MAPPER" in system:
                return json.dumps(embed)
            if "GAP REVIEWER" in system:
                return json.dumps(empty_gaps)
            if "ENTITY RESOLUTION" in system:
                return json.dumps({"resolutions": [], "new": ["Acme"]})
            raise AssertionError(f"unexpected system prompt: {system[:50]}")

        class _M:
            def complete(self, *, system: str, user: str):
                return responder(system, user)

        seen: dict = {}
        real = v2.resolve_entities

        def recorder(*a, **kw):
            seen.update(kw)
            return real(*a, **kw)

        monkeypatch.setattr(v2, "resolve_entities", recorder)
        monkeypatch.setattr(
            v2, "search_graph",
            lambda sdk, embed_list, story, **kw: {
                "entities": [{"id": "obj-acme", "name": "Acme",
                              "kind": "core:organisation"}],
                "points": [], "events": [], "degraded": False})
        out = v2.extract_session_v2(
            _M(), [{"role": "user", "content": "Acme signed the deal."}],
            session_id="s1")
        assert out["payload"] is not None, out
        assert "facts" in seen, (
            "extract_session_v2 did not pass the facts reader's output to "
            "resolve_entities — the D-1 second door is open for every search "
            "table built by another caller")
        assert isinstance(seen["facts"], dict), seen

    def test_the_orchestrator_holds_a_withheld_spelling_the_resolver_called_new(
            self, monkeypatch):
        """The CONSUMER half of the withheld-spelling hold (round-26 review, P2).

        `test_a_withheld_spelling_is_held_rather_than_read_as_absent` pins the
        PRODUCER — that `search_graph` names what the fold withheld. But the only
        code that turns that key into a hold is the orchestrator loop, and deleting
        it left both tests green while the defect returned: `entities == []`, the
        D3 pass runs, the resolver declares the name NEW, and the entity is
        CREATED. So the loop needs its own red.

        The model here declares `new: ["Acme"]` on purpose — the strongest form. A
        withheld spelling is unreadable, not absent, so even a resolver that would
        mint it must not be allowed to: §4.4 I1 licenses a create only from a
        lookup that SUCCEEDED.
        """
        embed = {"entities": [{"name": "Acme", "kind": "core:organisation"}],
                 "events": [],
                 "points": [{"content": "Acme signed the deal",
                             "pointKind": "statement",
                             "about_entities": ["Acme"]}],
                 "operators": [], "chain_notes": [],
                 "link_before_create": []}
        empty_gaps = {"entities": [], "events": [], "points": [],
                      "operators": [], "chain_notes": [],
                      "link_before_create": []}

        def responder(system, user):
            if "STORY SUMMARIZER" in system:
                return "Acme signed the deal."
            if "GRAPH MAPPER" in system:
                return json.dumps(embed)
            if "GAP REVIEWER" in system:
                return json.dumps(empty_gaps)
            if "ENTITY RESOLUTION" in system:
                return json.dumps({"resolutions": [], "new": ["Acme"]})
            raise AssertionError(f"unexpected system prompt: {system[:50]}")

        class _M:
            def complete(self, *, system: str, user: str):
                return responder(system, user)

        monkeypatch.setattr(
            v2, "search_graph",
            lambda sdk, embed_list, story, **kw: {
                "entities": [],                          # every row withheld
                # …and NAMED — twice, in two spellings: the hold de-dupes on FOLDS,
                # so a fold-equal duplicate must not become a second hold (round-27
                # review: this arm was untested and reverting it stayed green).
                "entities_unresolved": ["Acme", "acme"],
                "points": [], "events": [], "degraded": False})
        out = v2.extract_session_v2(
            _M(), [{"role": "user", "content": "Acme signed the deal."}],
            session_id="s1")
        assert out["payload"] is not None, out
        created = [e.get("name") for e in out["payload"].get("entities") or []]
        assert created == [], (
            "a withheld spelling was declared new and CREATED; the orchestrator "
            f"did not turn `entities_unresolved` into a hold — created={created!r} "
            f"held={out.get('resolution_held')!r}")
        held = [h.get("name") for h in out.get("resolution_held") or []]
        assert held == ["Acme"], (
            "the withheld name must be HELD exactly once, never created — one hold "
            f"per FOLD, not per spelling — held={held!r}")

    def test_a_resolved_mention_is_not_also_reported_held_under_another_spelling(
            self, monkeypatch):
        """A hold is a RECORDED loss; `resolve_entities`' invariant says a resolved
        name is never also reported held (round-26 review, P3).

        The withheld graph row is spelled `acme` while the mention in the story
        resolves to `Acme` (a genuine name hit against a visible candidate).
        Compared by exact string, the de-dupe missed the match and appended a
        `disambiguation_undecided` hold plus an `entity_identity_held` census row
        for a run where nothing was held.
        """
        embed = {"entities": [{"name": "Acme", "kind": "core:organisation"}],
                 "events": [],
                 "points": [{"content": "Acme signed",
                             "pointKind": "statement",
                             "about_entities": ["Acme"]}],
                 "operators": [], "chain_notes": [],
                 "link_before_create": []}
        empty_gaps = {"entities": [], "events": [], "points": [],
                      "operators": [], "chain_notes": [],
                      "link_before_create": []}

        def responder(system, user):
            if "STORY SUMMARIZER" in system:
                return "Acme signed."
            if "GRAPH MAPPER" in system:
                return json.dumps(embed)
            if "GAP REVIEWER" in system:
                return json.dumps(empty_gaps)
            if "ENTITY RESOLUTION" in system:
                return json.dumps({"resolutions": [], "new": []})
            raise AssertionError(f"unexpected system prompt: {system[:50]}")

        class _M:
            def complete(self, *, system: str, user: str):
                return responder(system, user)

        monkeypatch.setattr(
            v2, "search_graph",
            lambda sdk, embed_list, story, **kw: {
                "entities": [{"id": "obj-acme", "name": "Acme",
                              "kind": "core:organisation"}],
                "entities_unresolved": ["acme"],   # the same row, lower-cased
                "points": [], "events": [], "degraded": False})
        out = v2.extract_session_v2(
            _M(), [{"role": "user", "content": "Acme signed."}],
            session_id="s1")
        assert out["payload"] is not None, out
        held = [h.get("name") for h in out.get("resolution_held") or []]
        assert held == [], (
            "a RESOLVED mention was also reported held because the de-dupe "
            f"compared spellings instead of folds — held={held!r}")

    def test_a_raising_facts_reader_still_yields_the_hold_population(
            self, monkeypatch):
        """The facts read is optional INPUT; taking the D3 pass with it would
        create what S3 could not identify (round-2 review, blocking).

        `_entity_verdict_facts` costs four label reads per capture, so a
        transient raise is realistic. Evaluated INLINE inside the pass's own
        `try`, the raise skipped `resolve_entities` entirely: `resolution_held`
        stayed `[]`, `execute_embed` was handed `held_entities={}`, and the
        `_norm(name) in _entity_holds` skip plus `_strip_carriers` both went
        inert — so an ambiguous name was MINTED and kept as a live reference.
        That is the §4.4 I1 inversion ("a lookup that FAILED licensing a
        CREATE") this issue exists to remove, and it is narrower than the
        pre-#12296 behaviour the docstring used to claim: a healthy S3 always
        produced the hold population.

        The name here matches nothing in the prior set and the model declines to
        call it new, which is the disambiguation-undecided HOLD.
        """
        embed = {"entities": [{"name": "Acme", "kind": "core:organisation"}],
                 "events": [],
                 "points": [{"content": "Acme signed the deal",
                             "pointKind": "statement",
                             "about_entities": ["Acme"]}],
                 "operators": [], "chain_notes": [],
                 "link_before_create": []}
        empty_gaps = {"entities": [], "events": [], "points": [],
                      "operators": [], "chain_notes": [],
                      "link_before_create": []}

        def responder(system, user):
            if "STORY SUMMARIZER" in system:
                return "Acme signed the deal."
            if "GRAPH MAPPER" in system:
                return json.dumps(embed)
            if "GAP REVIEWER" in system:
                return json.dumps(empty_gaps)
            if "ENTITY RESOLUTION" in system:
                # neither a resolution nor a declaration of newness → HOLD
                return json.dumps({"resolutions": [], "new": []})
            raise AssertionError(f"unexpected system prompt: {system[:50]}")

        class _M:
            def complete(self, *, system: str, user: str):
                return responder(system, user)

        def boom(*a, **kw):
            raise RuntimeError("graph read timed out")

        monkeypatch.setattr(v2, "_entity_verdict_facts", boom)
        monkeypatch.setattr(
            v2, "search_graph",
            lambda sdk, embed_list, story, **kw: {
                "entities": [{"id": "obj-other", "name": "Other",
                              "kind": "core:organisation"}],
                "points": [], "events": [], "degraded": False})
        out = v2.extract_session_v2(
            _M(), [{"role": "user", "content": "Acme signed the deal."}],
            session_id="s1")
        assert out["payload"] is not None, out
        held = [h.get("name") for h in out.get("resolution_held") or []]
        assert held == ["Acme"], (
            "a raising facts reader emptied the hold population; an entity S3 "
            f"could not identify would be created — held={held!r} "
            f"errors={out.get('errors')!r}")
        assert "entity verdict facts unavailable" in " ".join(
            out.get("errors") or []), (
            "the skipped vetoes must be recorded, not silent: "
            f"errors={out.get('errors')!r}")


class TestTheFactsReader:
    def test_a_merged_carrier_reads_as_retired_and_the_survivor_as_a_group(
            self, sdk_factory):
        sdk = sdk_factory()
        _merged_pair(sdk)
        facts = v2._entity_verdict_facts(
            sdk, [{"id": "obj-carrier"}, {"id": "obj-survivor"}])
        assert facts["obj-carrier"]["retired"] is True
        assert facts["obj-carrier"]["dependents"] == 0
        assert facts["obj-survivor"]["retired"] is False
        assert facts["obj-survivor"]["dependents"] == 1

    def test_a_target_less_rejection_reads_as_suppressed(self, sdk_factory):
        sdk = sdk_factory()
        _create_object(sdk, "obj-rejected", "the plan",
                       dedup_reviewed="reject", reviewed=True)
        facts = v2._entity_verdict_facts(sdk, [{"id": "obj-rejected"}])
        assert facts["obj-rejected"]["suppressed"] is True

    def test_a_targeted_rejection_is_not_suppressed(self, sdk_factory):
        """It is PAIR-scoped; the verdict layer must not turn one pair's verdict
        into a blanket refusal."""
        sdk = sdk_factory()
        _create_object(sdk, "obj-rejected", "the plan",
                       dedup_reviewed="reject", reviewed=True,
                       dedup_target_id="obj-other")
        facts = v2._entity_verdict_facts(sdk, [{"id": "obj-rejected"}])
        assert facts["obj-rejected"]["suppressed"] is False

    def test_the_survivor_facts_carry_its_aliases(self, sdk_factory):
        """The alias escape's input, read from a real merge.

        `normalize_entity_name` drops a leading article, so `the team` is stored as
        `team` — and the veto compares with the SAME fold, so the two cannot
        disagree about a spelling.
        """
        sdk = sdk_factory()
        _merged_pair(sdk)
        facts = v2._entity_verdict_facts(sdk, [{"id": "obj-survivor"}])
        assert "team" in facts["obj-survivor"]["aliases"], facts

    def test_no_candidates_means_no_read(self):
        class _Sdk:
            def _get_proj(self):        # pragma: no cover - must not be called
                raise AssertionError("no candidate ids, no read")

        assert v2._entity_verdict_facts(_Sdk(), []) == {}
