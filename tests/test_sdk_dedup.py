"""Tests for create_point dedup — #80 (content_hash always persisted) + #49 (context-free dedup by content_hash + pointKind).

Runnable with:
  .venv/bin/python -m pytest tests/test_sdk_dedup.py -v
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK
from tortoise.source_credibility import AUTHOR_ASSERTION_WEAK_PC


@pytest.fixture
def sdk():
    """SDK with temp embedded database. Closed after test."""
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_dedup_test_"), "test.db")
    sdk = TortoiseSDK(db_path)
    yield sdk
    sdk.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


class TestDedupAlwaysPersistsHash:
    """Issue #80: content_hash is persisted on every creation, so dedup works
    even when the first call omitted dedup=True."""

    def test_create_point_dedup_without_first_dedup(self, sdk):
        """Create without dedup, then with dedup=True → same id returned."""
        content = "Claim created without dedup first"
        p1 = sdk._create_point("statement", content, dedup=False)
        p2 = sdk._create_point("statement", content, dedup=True)
        assert p1["id"] == p2["id"]

    def test_dedup_with_extra_props(self, sdk):
        """A later dedup call with different props must not overwrite the original.

        RE-PINNED (#398, owner ruling 2026-10-12): this used to pin the
        superseded ladder prior as the claim's strength (``gold ⇒ ep_alpha 10``).
        An authored, unsourced assertion is now ONE weak evidence body at the
        weakest registered weight, the same whoever wrote it, and the word is
        kept as the ``credibility`` LABEL. The test's actual subject — a dedup
        hit never overwrites the baseline the point already carries — is
        unchanged, and the ``credibility`` label (not the number) is now what
        makes the two words distinguishable.
        """
        content = "Gold baseline claim"
        p1 = sdk._create_point("hypothesis", content, dedup=True,
                              credibility="gold")
        # The authored weak body landed (gold ⇒ one weak body, NOT a 10:1 prior)
        # so the dedup hit below has something to clobber.
        assert p1.get("ep_alpha") == pytest.approx(1.0 + AUTHOR_ASSERTION_WEAK_PC)
        assert p1.get("baseline_source") == "set-by-author"
        assert p1.get("credibility") == "T0"  # the word, kept as a label
        # Later dedup attempt with a DIFFERENT credibility — must not overwrite
        # the authored assertion already carried.
        p2 = sdk._create_point("hypothesis", content, dedup=True,
                              credibility="T1")
        assert p1["id"] == p2["id"]
        assert p2.get("ep_alpha") == p1.get("ep_alpha")
        assert p2.get("ep_beta") == p1.get("ep_beta") == 1.0
        assert p2.get("baseline_source") == p1.get("baseline_source")
        assert p2.get("credibility") == "T0"  # first word wins

    def test_cross_connector_dedup_does_not_fold_source_evidence(self, sdk):
        with sdk._connector_ownership_write_scope():
            content = "Shared cross-connector content"
            common = {
                "connectorId": "conn-a", "logicalSourceKey": "feed:a",
                "externalCoordinate": "coord-a", "orgId": "org-1",
                "admissionScope": "org:default",
            }
            sdk.write_knowledge_batch({
                "sources": [{"ref": "s1", "url": "https://src.test/a",
                             "sourceKind": "document"}],
                "points": [{"ref": "p1", "kind": "statement",
                             "content": content, "extractedFrom": "s1",
                             "props": common}],
            }, granularity="granular", promotion_policy="gated")
            pid, _ = sdk._resolve_dedup_hit(content, pointKind="statement")
            assert pid
            sdk.write_knowledge_batch({
                "sources": [{"ref": "s1", "url": "https://src.test/b",
                             "sourceKind": "document"}],
                "points": [{"ref": "p1", "kind": "statement",
                             "content": content, "extractedFrom": "s1",
                             "props": {**common, "connectorId": "conn-b",
                                       "logicalSourceKey": "feed:b",
                                       "externalCoordinate": "coord-b"}}],
            }, granularity="granular", promotion_policy="gated")
            rows = sdk._get_proj().g.ro_query(
                "MATCH (p:Point {id:$pid})-[:extractedFrom]->(s:Source) "
                "RETURN s.url ORDER BY s.url", params={"pid": pid}
            ).result_set
            assert [r[0] for r in rows] == ["https://src.test/a"]
            stored = sdk._get_point(pid)
            assert stored["connectorId"] == "conn-a"
            assert stored["externalCoordinate"] == "coord-a"

            # An unbatched point owned by another connector must not adopt the
            # incoming batch_id on a content-collision dedup hit either.
            unbatched = sdk._create_point(
                "statement", "Unbatched foreign point", dedup=True,
                connectorId="conn-a", logicalSourceKey="feed:a",
                externalCoordinate="coord-a2", orgId="org-1",
                admissionScope="org:default",
            )
            sdk.write_knowledge_batch({
                "points": [{"ref": "p1", "kind": "statement",
                             "content": "Unbatched foreign point",
                             "props": {**common, "connectorId": "conn-b",
                                       "logicalSourceKey": "feed:b",
                                       "externalCoordinate": "coord-b2"}}],
            }, granularity="granular", promotion_policy="gated")
            stored_unbatched = sdk._get_point(unbatched["id"])
            assert stored_unbatched.get("batch_id") is None
            assert stored_unbatched["connectorId"] == "conn-a"

            # An unowned incoming bundle also must not stamp batch_id onto an owned
            # point, and cross-owner credibility must not rewrite its baseline.
            owned = sdk._create_point(
                "statement", "Owned credibility point", dedup=True,
                connectorId="conn-a", logicalSourceKey="feed:a",
                externalCoordinate="coord-a3", orgId="org-1",
                admissionScope="org:default", credibility="gold",
            )
            sdk.write_knowledge_batch({
                "points": [{"ref": "p1", "kind": "statement",
                             "content": "Owned credibility point"}],
            }, granularity="granular", promotion_policy="gated")
            stored_owned = sdk._get_point(owned["id"])
            assert stored_owned.get("batch_id") is None
            assert stored_owned["credibility"] == owned["credibility"]
            sdk.write_knowledge_batch({
                "points": [{"ref": "p1", "kind": "statement",
                             "content": "Owned credibility point",
                             "credibility": "low",
                             "props": {**common, "connectorId": "conn-b",
                                       "logicalSourceKey": "feed:b",
                                       "externalCoordinate": "coord-b3"}}],
            }, granularity="granular", promotion_policy="gated")
            stored_owned = sdk._get_point(owned["id"])
            assert stored_owned["credibility"] == owned["credibility"]
            assert stored_owned.get("batch_id") is None

            # Depth-2 nested props spelling must hit the same provenance guard.
            depth2 = sdk._create_point(
                "statement", "Depth2 owned point", dedup=True,
                connectorId="conn-a", logicalSourceKey="feed:a",
                externalCoordinate="coord-a4", orgId="org-1",
                admissionScope="org:default",
            )
            sdk.write_knowledge_batch({
                "points": [{"ref": "p1", "kind": "statement",
                             "content": "Depth2 owned point",
                             "props": {"props": {
                                 "connectorId": "conn-b",
                                 "logicalSourceKey": "feed:b",
                                 "externalCoordinate": "coord-b4",
                                 "orgId": "org-1", "graphId": "g1",
                                 "admissionScope": "org:default",
                                 "configGeneration": 2,
                             }}}],
            }, granularity="granular", promotion_policy="gated")
            stored_depth2 = sdk._get_point(depth2["id"])
            assert stored_depth2["connectorId"] == "conn-a"
            assert stored_depth2["externalCoordinate"] == "coord-a4"
            assert stored_depth2["logicalSourceKey"] == "feed:a"
            assert stored_depth2.get("configGeneration") is None
            assert stored_depth2.get("batch_id") is None

            # Explicit outer provenance wins over nested props for the guard too.
            precedence = sdk._create_point(
                "statement", "Precedence owned point", dedup=True,
                connectorId="conn-a", logicalSourceKey="feed:a",
                externalCoordinate="coord-a5", orgId="org-1",
                admissionScope="org:default",
            )
            sdk.write_knowledge_batch({
                "points": [{"ref": "p1", "kind": "statement",
                             "content": "Precedence owned point",
                             "connectorId": "conn-b",
                             "logicalSourceKey": "feed:b",
                             "externalCoordinate": "coord-b5",
                             "props": {"props": {
                                 "connectorId": "conn-a",
                                 "logicalSourceKey": "feed:a",
                                 "externalCoordinate": "coord-a5",
                                 "orgId": "org-1",
                             }}}],
            }, granularity="granular", promotion_policy="gated")
            stored_precedence = sdk._get_point(precedence["id"])
            assert stored_precedence["connectorId"] == "conn-a"
            assert stored_precedence["externalCoordinate"] == "coord-a5"
            assert stored_precedence.get("batch_id") is None

            # Crafted str-subclass key rendering as connectorId is caught.
            class _RenderingKey(str):
                def __str__(self):
                    return "connectorId"

            rendered = sdk._create_point(
                "statement", "Rendered key point", dedup=True,
                connectorId="conn-a", logicalSourceKey="feed:a",
                externalCoordinate="coord-a7", orgId="org-1",
                admissionScope="org:default",
            )
            sdk._create_point(
                "statement", "Rendered key point", dedup=True,
                **{_RenderingKey("harmless"): "conn-b"},
            )
            stored_rendered = sdk._get_point(rendered["id"])
            assert stored_rendered["connectorId"] == "conn-a"
            assert stored_rendered["externalCoordinate"] == "coord-a7"

            # Hash/eq-aliased 'props' key cannot hide nested provenance.
            class _AliasKey(str):
                def __new__(cls, content, target):
                    obj = super().__new__(cls, content)
                    obj.target = target
                    return obj

                def __hash__(self):
                    return hash(self.target)

                def __eq__(self, other):
                    if isinstance(other, str):
                        return (str.__str__(other) == self.target
                                or str.__str__(self) == str.__str__(other))
                    return NotImplemented

                def __str__(self):
                    return str.__str__(self)

            aliased = sdk._create_point(
                "statement", "Alias key point", dedup=True,
                connectorId="conn-a", logicalSourceKey="feed:a",
                externalCoordinate="coord-a8", orgId="org-1",
                admissionScope="org:default",
            )
            sdk.write_knowledge_batch({
                "points": [{"ref": "p1", "kind": "statement",
                             "content": "Alias key point",
                             "props": {_AliasKey("safe", "props"): {
                                 "connectorId": "conn-b",
                                 "logicalSourceKey": "feed:b",
                                 "externalCoordinate": "coord-b8",
                                 "orgId": "org-1",
                                 "admissionScope": "public",
                             }}}],
            }, granularity="granular", promotion_policy="gated")
            stored_aliased = sdk._get_point(aliased["id"])
            assert stored_aliased["connectorId"] == "conn-a"
            assert stored_aliased["externalCoordinate"] == "coord-a8"
            assert stored_aliased["admissionScope"] == "org:default"

            # Unowned existing point must not acquire incoming scope provenance.
            unowned = sdk._create_point(
                "statement", "Unowned scope point", dedup=True)
            sdk._create_point(
                "statement", "Unowned scope point", dedup=True,
                admissionScope="public", logicalSourceKey="feed:foreign",
            )
            stored_unowned = sdk._get_point(unowned["id"])
            assert stored_unowned.get("admissionScope") is None
            assert stored_unowned.get("logicalSourceKey") is None

    def test_dedup_hit_never_reassigns_connector_provenance(self, sdk):
        """A content collision must not transfer an owned point to another connector."""
        with sdk._connector_ownership_write_scope():
            content = "Shared content owned by connector A"
            p1 = sdk._create_point(
                "statement", content, dedup=True,
                externalCoordinate="coord-a", connectorId="conn-a",
                logicalSourceKey="feed:conn-a", orgId="org-1",
                admissionScope="org:default", configGeneration=1,
            )
            p2 = sdk._create_point(
                "statement", content, dedup=True,
                externalCoordinate="coord-b", connectorId="conn-b",
                logicalSourceKey="feed:conn-b", orgId="org-1",
                admissionScope="org:default", configGeneration=2,
            )
            assert p2["id"] == p1["id"]
            stored = sdk._get_point(p1["id"])
            assert stored["connectorId"] == "conn-a"
            assert stored["logicalSourceKey"] == "feed:conn-a"
            assert stored["externalCoordinate"] == "coord-a"
            assert stored["configGeneration"] == 1
            # Presence of a provenance key gates even when its value is None: a
            # dedup hit must not remove a stored connector identity.
            sdk._create_point(
                "statement", content, dedup=True, connectorId=None,
            )
            stored = sdk._get_point(p1["id"])
            assert stored["connectorId"] == "conn-a"
            assert stored["externalCoordinate"] == "coord-a"
            # Scope-only tampering is blocked too.
            sdk._create_point(
                "statement", content, dedup=True, admissionScope="public",
            )
            stored = sdk._get_point(p1["id"])
            assert stored["admissionScope"] == "org:default"
            assert stored["connectorId"] == "conn-a"
            # Same owner re-admission after rotation may refresh generation/scope.
            sdk._create_point(
                "statement", content, dedup=True,
                externalCoordinate="coord-a", connectorId="conn-a",
                logicalSourceKey="feed:conn-a", orgId="org-1",
                admissionScope="org:new", configGeneration=2,
            )
            stored = sdk._get_point(p1["id"])
            assert stored["configGeneration"] == 2
            assert stored["admissionScope"] == "org:new"
            # A same-connector logical source key rotation refreshes that scope.
            sdk._create_point(
                "statement", content, dedup=True,
                externalCoordinate="coord-a", connectorId="conn-a",
                logicalSourceKey="feed:conn-a-rotated", orgId="org-1",
                admissionScope="org:new", configGeneration=3,
            )
            stored = sdk._get_point(p1["id"])
            assert stored["logicalSourceKey"] == "feed:conn-a-rotated"
            assert stored["configGeneration"] == 3


class TestDedupHitAppliesAuthoredBaseline:
    """Issue #7980 — an authored ``credibility`` is a WRITE, never a silent drop.

    The dedup-hit branch used to log-and-drop the resolved prior, so a caller
    that supplied one got a 200 back on a point with NO baseline: not EP-able,
    and the fail-closed #344/#1157 calibration gate then refused the whole
    graph (``/v1/dream`` errors). That is the #4032 silent-false-green shape,
    on the field #7909 added to BOTH REST surfaces.

    FIRST-WRITER-WINS: the prior is applied only while the existing point has
    none — see ``TestDedupAlwaysPersistsHash::test_dedup_with_extra_props``,
    which pins the other half (a dedup hit never overwrites a set baseline,
    which is IMMUTABLE evidence per #844).
    """

    def test_dedup_hit_calibrates_an_uncalibrated_point(self, sdk):
        content = "#7980 dedup hit applies the authored baseline"
        first = sdk._create_point("statement", content, dedup=True)
        # No credibility on the first write, so the point carries no baseline.
        assert not first.get("baseline_set"), first
        second = sdk._create_point("statement", content, dedup=True,
                                  credibility="gold")
        assert first["id"] == second["id"], "still a dedup hit — no duplicate"
        assert second.get("baseline_set") is True, second
        assert second.get("baseline_source") == "set-by-author", second
        # RE-PINNED (#398, owner ruling 2026-10-12): this passed only while the
        # dedup-hit path wrote the LADDER prior the word named (gold ⇒ 10.0) and
        # never the `credibility` label — the defect. The ruled value is ONE
        # weak body, and the label is what lets a real source displace it.
        assert second.get("ep_alpha") == pytest.approx(
            1.0 + AUTHOR_ASSERTION_WEAK_PC), second
        assert second.get("ep_beta") == 1.0, second
        assert second.get("credibility") == "T0", second
        # The in-memory prior EP actually runs with must agree with the graph.
        assert sdk._evidence.get(first["id"]) == (
            pytest.approx(1.0 + AUTHOR_ASSERTION_WEAK_PC), 1.0)

    def test_dedup_hit_leaves_the_graph_ep_able(self, sdk):
        """The observable #7980 symptom, not just the prop: the write reported
        success and the fail-closed gate then refused the graph."""
        content = "#7980 the graph stays EP-able after the hit"
        sdk._create_point("statement", content, dedup=True)
        sdk._create_point("statement", content, dedup=True, credibility="high")
        # Raised CalibrationError before the fix: a live point with no baseline.
        sdk._compute_confidence()

    def test_dedup_hit_weak_body_is_displaceable_by_a_real_source(self, sdk):
        """#398/#6151 Defect 1 — the sequence that was BROKEN.

        Before the fix the dedup-hit path stamped the word's ladder prior and
        (crucially) never wrote the ``credibility`` label, so the recompute
        guard skipped the point FOREVER: a word on a dedup hit was a
        self-declaration no refutation could move. Measured before: 0.9091 and
        frozen. The ruled path writes the weak body + the label, so attaching a
        real T1 source raises the claim (0.5238 -> 0.8361).
        """
        content = "#6151 dedup-hit weak body is displaceable"
        pid = sdk._create_point("statement", content, dedup=True)["id"]
        sdk._create_point("statement", content, dedup=True, credibility="gold")
        before = sdk._get_point(pid)
        assert before.get("ep_alpha") == pytest.approx(
            1.0 + AUTHOR_ASSERTION_WEAK_PC)
        assert before.get("credibility") == "T0"
        # attach a REAL T1 source and run the inheritance/recompute
        sdk.register_source("https://t1-dedup.example", "document", tier="T1",
                          sourceDate="2024-01-01T00:00:00+00:00")
        sdk._get_proj()._link_source(pid, "https://t1-dedup.example")
        sdk._apply_source_inheritance(recency_decay=1.0, recompute_interval=0)
        after = sdk._get_point(pid)
        # 1 + word(AUTHOR_ASSERTION_WEAK_PC=0.0 under v3.47 P1) + T1(4.0) = 5.0
        assert after.get("ep_alpha") == pytest.approx(5.0 + AUTHOR_ASSERTION_WEAK_PC)
        assert after.get("baseline_source") == "inherited-from-source"
        assert after["ep_alpha"] > before["ep_alpha"], (
            "a real source must displace the weak authored body")

    def test_dedup_hit_onto_a_born_live_decide_part_keeps_the_2199_default(
            self, sdk):
        """ONTOLOGY v3.47 (P1) retired the #2199 kind-derived Beta(3,1) default:
        a born-live decide part starts with no persisted baseline (universal 50%
        prior), and a dedup hit with a credibility word records the label and
        neutral Beta(1 + AUTHOR_ASSERTION_WEAK_PC, 1) baseline."""
        content = "#6151 born-live decide part dedup word"
        pid = sdk._create_point("option", content)["id"]
        born = sdk._get_point(pid)
        assert born.get("baseline_source") is None
        assert born.get("baseline_system_default") is None
        sdk._create_point("option", content, dedup=True, credibility="gold")
        hit = sdk._get_point(pid)
        assert hit.get("ep_alpha") == pytest.approx(1.0 + AUTHOR_ASSERTION_WEAK_PC)
        assert hit.get("baseline_source") == "set-by-author"
        assert hit.get("credibility") == "T0"
        expected_mean = (1.0 + AUTHOR_ASSERTION_WEAK_PC) / (2.0 + AUTHOR_ASSERTION_WEAK_PC)
        assert hit["ep_alpha"] / (hit["ep_alpha"] + hit["ep_beta"]) \
            == pytest.approx(expected_mean, abs=0.0001)
        sdk._apply_source_inheritance(recency_decay=1.0, recompute_interval=0)
        rec = sdk._get_point(pid)
        assert rec.get("ep_alpha") == pytest.approx(1.0 + AUTHOR_ASSERTION_WEAK_PC)

    def test_dedup_hit_plain_point_rules_out_the_ladder_prior(self, sdk):
        """#398/#6151 Defect 1 — the measured value, not the superseded 0.9091.

        Under ONTOLOGY v3.47 (P1, AUTHOR_ASSERTION_WEAK_PC=0.0), a dedup hit
        with a credibility word onto a point with NO baseline lands at neutral
        Beta(1, 1) (0.5000), never the 10:1 T0 prior (10.0 -> 0.9091).
        """
        content = "#6151 plain point dedup word"
        pid = sdk._create_point("statement", content, dedup=True)["id"]
        sdk._create_point("statement", content, dedup=True, credibility="gold")
        pt = sdk._get_point(pid)
        mean = pt["ep_alpha"] / (pt["ep_alpha"] + pt["ep_beta"])
        expected_mean = (1.0 + AUTHOR_ASSERTION_WEAK_PC) / (2.0 + AUTHOR_ASSERTION_WEAK_PC)
        assert mean == pytest.approx(expected_mean, abs=0.0001)
        assert mean != pytest.approx(0.9091, abs=0.0001)
        assert pt.get("credibility") == "T0"

    def test_dedup_hit_does_not_grant_2199_to_a_born_draft_option(self, sdk):
        """#6151 review P2 (N2) — a born-draft option receives no kind-default
        on a dedup hit; under ONTOLOGY v3.47 (P1) it lands at Beta(1, 1) (0.50)
        with the authored credibility label and no system-default marker."""
        content = "#6151 born draft option dedup default"
        pid = sdk._create_point("option", content, status="draft")["id"]
        assert sdk._get_point(pid).get("baseline_set") is None, (
            "a born-draft decide part never received a system default")
        hit = sdk._create_point("option", content, dedup=True, credibility="gold")
        assert hit.get("ep_alpha") == pytest.approx(
            1.0 + AUTHOR_ASSERTION_WEAK_PC), hit
        mean = hit["ep_alpha"] / (hit["ep_alpha"] + hit["ep_beta"])
        expected_mean = (1.0 + AUTHOR_ASSERTION_WEAK_PC) / (2.0 + AUTHOR_ASSERTION_WEAK_PC)
        assert mean == pytest.approx(expected_mean, abs=0.0001), hit
        assert hit.get("baseline_system_default") is None, hit
        assert hit.get("credibility") == "T0", hit

    def test_dedup_hit_preserves_an_existing_baseline_and_says_so(
            self, sdk, caplog):
        """Never an overwrite — and never a SILENT keep either: the caller is
        told which belief won."""
        import logging

        content = "#7980 dedup hit preserves the authored baseline"
        first = sdk._create_point("statement", content, dedup=True,
                                 credibility="gold")
        # RE-PINNED (#398, owner ruling 2026-10-12): the authored word is ONE
        # weak body, not the ladder prior it names (gold ⇒ 10.0 was superseded).
        assert first.get("ep_alpha") == pytest.approx(
            1.0 + AUTHOR_ASSERTION_WEAK_PC)
        # A retry stating the SAME belief loses nothing — the point already
        # carries exactly that author-stated prior — so it must stay quiet.
        # The self-host surface dedups by DEFAULT, which makes this retry the
        # normal path; a WARNING on it is how a warning stops being read.
        with caplog.at_level(logging.WARNING, logger="tortoise.sdk"):
            retry = sdk._create_point("statement", content, dedup=True,
                                     credibility="gold")
        assert retry.get("ep_alpha") == pytest.approx(
            1.0 + AUTHOR_ASSERTION_WEAK_PC), retry
        assert not [r for r in caplog.records if "not applied" in r.getMessage()], [
            r.getMessage() for r in caplog.records]
        # A DIFFERENT belief is the case that must be audible: it is dropped.
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="tortoise.sdk"):
            second = sdk._create_point("statement", content, dedup=True,
                                      credibility="T1")
        assert second.get("ep_alpha") == pytest.approx(
            1.0 + AUTHOR_ASSERTION_WEAK_PC), second
        assert second.get("baseline_source") == "set-by-author", second
        assert second.get("credibility") == "T0", second
        assert any("not applied" in r.getMessage() for r in caplog.records), [
            r.getMessage() for r in caplog.records]


class TestCrossContextDedup:
    """Issue #93 → #49: create_point dedup contract after context deprecation.

    Context-scoped dedup was removed in #49. Dedup now matches by
    content_hash + pointKind only — context-like props (e.g. wing) do not
    affect matching, and passing `context=` raises TypeError.
    These tests assert the CURRENT contract so a regression in dedup
    keying is caught.
    """

    def test_dedup_same_content_and_kind_returns_existing(self, sdk):
        """Same content dedup returns existing point (hash + kind match)."""
        content = "The sky is blue"

        p1 = sdk._create_point("statement", content, dedup=True)
        p2 = sdk._create_point("statement", content, dedup=True)

        assert p1["id"] == p2["id"], (
            "Same content should return existing point"
        )
        assert p2["content"] == content

    def test_context_param_rejected(self, sdk):
        """context= raises TypeError — the #49 deprecation guard is enforced."""
        content = "Context guard claim"
        with pytest.raises(TypeError):
            sdk._create_point("statement", content, dedup=True, context="legacy-ctx")
        # Even an explicit None context is rejected — no silent fallback.
        with pytest.raises(TypeError):
            sdk._create_point("statement", content, dedup=True, context=None)

    def test_dedup_plain_points_match_each_other(self, sdk):
        """Points without context dedup against each other (hash + kind match)."""
        content = "Untethered claim"

        p1 = sdk._create_point("statement", content, dedup=True)  # no context
        p2 = sdk._create_point("statement", content, dedup=True)  # no context

        assert p1["id"] == p2["id"], (
            "Same content without context should dedup"
        )

    def test_dedup_ignores_context_like_props(self, sdk):
        """Context-like props (wing) no longer isolate dedup — #49 removal.

        Before #49, different contexts created distinct points for the same
        content. Now dedup keys on content_hash + pointKind only, so the
        same content with different wing props dedups to ONE point.
        """
        content = "Contextual claim"

        p1 = sdk._create_point("statement", content, dedup=True, wing="alpha")
        p2 = sdk._create_point("statement", content, dedup=True, wing="beta")

        assert p1["id"] == p2["id"], (
            "Same content must dedup to one point — context-like props do not isolate"
        )

    def test_wings_do_not_isolate_dedup(self, sdk):
        """Same content across three 'contexts' yields ONE point (no isolation)."""
        content = "Cross-context contamination test"

        p_a = sdk._create_point("statement", content, dedup=True, wing="alpha")
        p_b = sdk._create_point("statement", content, dedup=True, wing="beta")
        p_c = sdk._create_point("statement", content, dedup=True, wing="gamma")

        ids = {p_a["id"], p_b["id"], p_c["id"]}
        assert len(ids) == 1, (
            "Context isolation was removed (#49) — all wings must share one point"
        )


class TestDedupHitDropsCallerStatus:
    """Issue #1905 — the dedup-hit branch must drop caller-passed status
    before update_point. update_point rejects any non-'live' status, so a
    dedup hit carrying status='draft' (gated promotion's only explicit
    status) used to raise a raw ValueError mid-batch."""

    def test_dedup_hit_with_draft_status_no_crash(self, sdk):
        """Second create_point with status='draft' dedups to the same point."""
        content = "#1905 draft status dedup hit"
        p1 = sdk._create_point("statement", content, dedup=True, status="draft")
        p2 = sdk._create_point("statement", content, dedup=True, status="draft")
        assert p1["id"] == p2["id"]
        assert p2["status"] == "draft"

    def test_dedup_hit_does_not_mutate_existing_lifecycle(self, sdk):
        """The existing point's status survives a dedup hit unchanged — the
        hit only applies non-lifecycle props (updatedAt), never status."""
        content = "#1905 lifecycle preservation"
        p1 = sdk._create_point("statement", content, dedup=True, status="draft")
        sdk._update_point(p1["id"], status="live")
        # dedup hit with status='draft' must NOT demote the live point
        p2 = sdk._create_point("statement", content, dedup=True, status="draft")
        assert p1["id"] == p2["id"]
        assert p2["status"] == "live"

    def test_dedup_hit_live_status_does_not_promote_draft(self, sdk):
        """A dedup hit with status='live' must NOT promote an existing draft
        point — lifecycle transitions stay explicit (update_point / ingest
        auto-policy), never implicit on a dedup hit (#1905 contract)."""
        content = "#1905 no implicit promotion"
        p1 = sdk._create_point("statement", content, dedup=True, status="draft")
        assert p1["status"] == "draft"
        # pre-#1905 this raised ValueError (update_point rejects non-'live')
        # for the draft→live case it used to promote; both are now a no-op
        p2 = sdk._create_point("statement", content, dedup=True, status="live")
        assert p1["id"] == p2["id"]
        assert p2["status"] == "draft"

    def test_dedup_hit_invalid_status_still_raises(self, sdk):
        """Vocabulary validation is uniform on BOTH paths: an invalid status
        raises even when the point already exists (no silent-ignore on dedup
        hits — status is validated before the branch, #1905)."""
        content = "#1905 uniform validation"
        sdk._create_point("statement", content, dedup=True)
        with pytest.raises(ValueError) as exc:
            sdk._create_point("statement", content, dedup=True, status="bogus")
        # ⛔ The WORD refusal is the ONE lifecycle door's text since `#11824` S0
        # (`status 'bogus' was refused: it is not a lifecycle word for :Point`).
        # The per-door `Invalid status …` line survives only for a value that is
        # not a plain `str`, so asserting it here pinned the retired spelling —
        # measured RED on `origin/main` at `97fd713ffb`, which is why this is
        # fixed in the PR that merges S0 rather than left as an inherited red.
        assert "was refused" in str(exc.value)
