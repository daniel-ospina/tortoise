"""#16155 — `issue_insight` recognizes the issue Objects the indexer writes.

The defect (owner-approved read-side fix): `_issue_insight`'s repo stage read
`_query(kind="observation", source="github", github_repo=repo)`, a Point-shaped
query for a kind ONTOLOGY §5 removed, while since **#1844** the GitHub indexer
writes **no Point** — an issue is `Object(pm:issue)` + lifecycle Events + a
Source.  The stage therefore never matched a real write: an ingested repository
answered `repo_not_indexed: true` (populated graph) or `no_prior_knowledge: true`
(zero Points), with "run tortoise_manage_sources(enable)" advice that was already
satisfied — a positive absence claim derived from a dead read.

This module drives the REAL write path (`GitHubIndexer` over a mock REST
transport) and asserts the READ contract, not the query text:

* a known imported issue is recognized in BOTH graph states (zero Points, and a
  graph with unrelated Points),
* the repository's own `prior_issues`/`open` counts are right, and a closed issue
  is not counted open (the close folds onto the POSITION axis),
* no cross-repo bleed — the two imported repos are deliberately `acme/widget` and
  `acme/widgets`, the adjacency a name prefix without its terminator would merge,
* a genuinely unindexed repo still fails closed, and a graph FAULT in the repo
  read surfaces as an error, never as an absence claim (#8447/#12378),
* the response contract is unchanged (no new top-level field, `data_points`
  never exceeds `limit`).
"""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import httpx
import pytest

from tests._freshness import future_iso
from tests._github_mock import MockGitHubTransport, gh_issue
from tortoise.indexer.github_indexer import GitHubIndexer
from tortoise.sdk import TortoiseSDK

WIDGET_TITLE = "Login crashes on refresh"
WIDGETS_TITLE = "Stylesheet overflow in the widget panel"

#: The response keys a caller may receive on the zero-semantic-hit route
#: (`mcp_server.py:6980`'s promise + the #8447 marker).  Pinned EXACTLY so a new
#: field cannot ride in unnoticed.
RESPONSE_KEYS = {
    "has_prior", "no_prior_knowledge", "repo_not_indexed",
    "data_points", "insight", "more_in_graph", "repo_stats", "truncated",
}


@pytest.fixture(autouse=True)
def _transport_context(monkeypatch):
    """The MCP handler needs an initialized transport mode (#236)."""
    from tortoise.mcp_auth import (  # noqa: I001
        _current_org_id, _current_org_limits, _transport_mode,
    )
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    _transport_mode.set("stdio")
    _current_org_id.set(None)
    _current_org_limits.set(None)
    yield
    _transport_mode.set(None)
    _current_org_id.set(None)
    _current_org_limits.set(None)


def _sdk(tmp_path) -> TortoiseSDK:
    return TortoiseSDK(os.path.join(str(tmp_path), "t.db"),
                       namespace=f"test_16155_{os.urandom(4).hex()}")


def _import_issues(sdk: TortoiseSDK, repo: str, issues: list[dict]) -> dict:
    """Run the REAL indexer for one repo against a mock GitHub REST transport."""
    transport = MockGitHubTransport(
        issues_by_repo={repo: issues}, repos=[repo])
    indexer = GitHubIndexer(
        "fake-token", httpx_client=httpx.AsyncClient(transport=transport))
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(indexer.index_repo(sdk, repo))
    finally:
        loop.close()


@pytest.fixture()
def imported(sdk):
    """Two repos imported through the real write path; no Points anywhere."""
    _import_issues(sdk, "acme/widget", [
        gh_issue(1, state="open", title=WIDGET_TITLE, repo="acme/widget"),
        gh_issue(2, state="closed", title="Login button misaligned",
                 repo="acme/widget", closed_at="2026-07-12T09:00:00Z"),
    ])
    _import_issues(sdk, "acme/widgets", [
        gh_issue(1, state="open", title=WIDGETS_TITLE, repo="acme/widgets"),
    ])
    return sdk


@pytest.fixture()
def sdk(tmp_path):
    return _sdk(tmp_path)


def _assert_recognized(result: dict, repo: str, *, prior: int, open_: int) -> None:
    """The recognition contract, asserted from the CALLER's side."""
    assert result["repo_stats"] == {
        "repo": repo, "prior_issues": prior, "open": open_}, (
        f"{repo} must be reported from the imported issue records, got "
        f"{result['repo_stats']!r}")
    assert result["repo_not_indexed"] is False, (
        f"{repo} IS indexed — the reply must not tell the agent to index it again")
    assert result["no_prior_knowledge"] is False
    assert result["has_prior"] is True, (
        "imported issue records ARE prior knowledge")
    # the remedy that was already satisfied must not be offered
    assert "no indexed issues" not in result["insight"]
    assert "tortoise_manage_sources" not in result["insight"], (
        "the reply must not recommend re-running whole-source setup")
    assert "no prior knowledge" not in result["insight"]
    # the repo record itself is served as a data point
    repo_rows = [dp for dp in result["data_points"] if dp["kind"] == "repo"]
    assert repo_rows, f"the repo stage must serve its evidence: {result['data_points']!r}"
    assert repo in repo_rows[0]["content"]
    # bounded contract: the repo row does not push data_points past `limit`
    # (asserted exactly at the two call sites below, which run the shipped
    # `limit=2` over a graph with NO semantic hit — so `== 1` is the claim; a
    # `<= 2` here was satisfied by any mutation of the append arm)
    assert len(result["data_points"]) == 1, result["data_points"]


class TestImportedIssuesAreRecognized:
    def test_zero_points_graph_state(self, imported):
        """The field-report state: 126 Objects, zero claims, nothing to find."""
        sdk = imported
        assert sdk._get_proj().g.ro_query(
            "MATCH (n:Point) RETURN count(n)").result_set[0][0] == 0, (
            "precondition: the import must mint NO Point (#1844)")

        result = sdk._issue_insight(title="Login crashes after refresh",
                                    repo="acme/widget")

        _assert_recognized(result, "acme/widget", prior=2, open_=1)
        # no new top-level field, and no invented truncation
        assert set(result) == RESPONSE_KEYS, sorted(set(result) ^ RESPONSE_KEYS)
        assert result["truncated"] is False
        # ⛔ The "no semantic match" arm's PROSE is the payload the caller acts
        # on: it must name BOTH counts the body carries, or it is a count the
        # caller cannot see (the #8447 polarity, one level down). Asserting the
        # numbers here is what makes swapping `prior_issues`/`open`, or restoring
        # the bare "No graph matches" sentence, redden (#16155 review A).
        assert result["insight"] == (
            "No graph claims match this issue title, but acme/widget has 2 prior "
            "issue(s) in the graph (1 open) — check them before filing."
        ), result["insight"]

    def test_populated_graph_state(self, imported):
        """Same repo, a graph that already holds unrelated claims."""
        sdk = imported
        sdk._create_point(kind="decision",
                          content="decision: ship the onboarding rework first")

        result = sdk._issue_insight(title="Login crashes after refresh",
                                    repo="acme/widget")

        _assert_recognized(result, "acme/widget", prior=2, open_=1)

    def test_a_semantic_hit_and_the_repo_row_respect_the_limit(self, imported):
        """The append arm: one semantic hit + the repo row at the shipped limit.

        `limit=2` is the shipped default; one gate-passing Point plus the repo row
        fills it exactly.
        """
        sdk = imported
        sdk._create_point(
            kind="decision",
            content="decision: login crashes come from stale refresh tokens")

        result = sdk._issue_insight(title="Login crashes after refresh",
                                   repo="acme/widget")

        assert result["has_prior"] is True
        assert len(result["data_points"]) == 2, result["data_points"]
        assert [dp["kind"] for dp in result["data_points"]] == ["decision", "repo"]
        assert result["insight"].startswith("at least 1") or \
            result["insight"].startswith("1 "), result["insight"]

    def test_the_repo_row_never_pushes_past_the_limit(self, imported):
        """The CAP itself: semantic hits already fill `limit`, so no repo row.

        This is where the cap bites (the one-hit case above always has room), and
        it is the assertion a cap deletion reddens: with the append uncapped,
        three rows would come back at `limit=2`.
        """
        sdk = imported
        sdk._create_point(
            kind="decision",
            content="decision: login crashes come from stale refresh tokens")
        sdk._create_point(
            kind="decision",
            content="decision: login crashes are also fixed by the refresh patch")

        result = sdk._issue_insight(title="Login crashes after refresh",
                                   repo="acme/widget")

        assert len(result["data_points"]) == 2, result["data_points"]
        assert all(dp["kind"] != "repo" for dp in result["data_points"]), (
            "the repo row must not be appended over the limit")
        assert result["repo_stats"]["prior_issues"] == 2

    def test_closed_issues_are_not_counted_open(self, imported):
        """A GitHub close folds onto the POSITION axis, not `github_state`."""
        sdk = imported
        row = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id:'github-issue-acme/widget-2'}) "
            "RETURN o.pipelineSlot, o.isClosed, o.status").result_set[0]
        assert row[0] == "terminal", (
            f"the close must fold to the terminal slot, got {row!r}")
        assert bool(row[1]) is True, f"isClosed must be true, got {row!r}"

        for title in ("anything at all", "Login button misaligned"):
            result = sdk._issue_insight(title=title, repo="acme/widget")
            assert result["repo_stats"]["open"] == 1, (
                f"the closed issue was counted open: {result['repo_stats']!r}")

    def test_a_legacy_position_less_closed_row_is_not_counted_open(self, imported):
        """A pre-S0 row carries `status='completed'` and no position at all."""
        from tortoise import github_map
        sdk = imported
        proj = sdk._get_proj()
        obj = github_map.issue_to_object(
            gh_issue(7, title="Old closed issue", repo="acme/legacy"),
            "acme/legacy")
        obj["status"] = "completed"      # the pre-#11824-S0 shape
        proj.apply(obj)
        assert proj.g.ro_query(
            "MATCH (o:Object {id:'github-issue-acme/legacy-7'}) "
            "RETURN o.pipelineSlot").result_set[0][0] is None, (
            "precondition: a legacy row carries NO position")

        result = sdk._issue_insight(title="Old closed issue", repo="acme/legacy")

        assert result["repo_stats"] == {
            "repo": "acme/legacy", "prior_issues": 1, "open": 0}, (
            "a `status='completed'` row with no position is CLOSED")

    def test_a_position_less_word_outside_the_map_is_not_counted_open(
            self, imported):
        """A legacy word OUTSIDE `_STATUS_TO_STATE` reads CLOSED, as the producer says.

        This is the arm that made a deny-list of CLOSED words insufficient on its
        own: `status='outdated'` is not a closed word, so with the Object
        read-leg vocabulary the row came out OPEN — while the indexer's own reader
        answers `closed` for a position-less wide-term row, and `ended.py` (via
        `live.TERMINAL_EXCLUDED_STATUSES`, which holds `outdated`) ends it. The
        same record would then be ended to the ended read and OPEN to this one
        (#16155 review A/C). The exclusion now comes from the vocabulary, which is
        the one owner of that answer.
        """
        from tortoise import github_map
        sdk = imported
        proj = sdk._get_proj()
        obj = github_map.issue_to_object(
            gh_issue(9, title="Wide-term legacy issue", repo="acme/legacy"),
            "acme/legacy")
        obj["status"] = "outdated"       # a word outside `_STATUS_TO_STATE`
        proj.apply(obj)
        assert proj.g.ro_query(
            "MATCH (o:Object {id:'github-issue-acme/legacy-9'}) "
            "RETURN o.pipelineSlot").result_set[0][0] is None, (
            "precondition: no position, so the legacy word decides")

        result = sdk._issue_insight(title="anything", repo="acme/legacy")

        assert result["repo_stats"] == {
            "repo": "acme/legacy", "prior_issues": 1, "open": 0}, (
            "a position-less word outside the map is CLOSED to the producer, "
            f"so it must not be counted open: {result['repo_stats']!r}")

    def test_a_stage_id_without_a_slot_does_not_skip_the_word(self, imported):
        """An ORPHAN `pipelineStageId` is not a position: the word still decides.

        The stage ID is resolvable to a slot only through the declaration, which a
        Cypher conjunct does not join — and `live._terminal_excluded`'s position
        arm cannot see `pipelineStageId` at all. So a presence test on the ID let a
        `pipelineStageId='done'` row with no slot skip the word fallback and read
        OPEN while the producer answers `closed` (its reader RESOLVES the id). The
        shape is reachable through the props door:
        `update_knowledge(id, pipelineStageId='done')` stores exactly this.
        """
        from tortoise import github_map
        sdk = imported
        proj = sdk._get_proj()
        obj = github_map.issue_to_object(
            gh_issue(13, title="Orphan stage id", repo="acme/legacy"),
            "acme/legacy")
        obj["status"] = "completed"       # the legacy CLOSED word
        obj["pipelineStageId"] = "done"     # resolves terminal, but no slot prop
        proj.apply(obj)
        row = proj.g.ro_query(
            "MATCH (o:Object {id:'github-issue-acme/legacy-13'}) "
            "RETURN o.pipelineSlot, o.pipelineStageId").result_set[0]
        assert row[0] is None and row[1] == "done", (
            f"precondition: an orphan stage id, no slot, got {row!r}")

        result = sdk._issue_insight(title="anything", repo="acme/legacy")

        assert result["repo_stats"] == {
            "repo": "acme/legacy", "prior_issues": 1, "open": 0}, (
            "an orphan stage id is not a position, so the legacy CLOSED word still "
            f"decides: {result['repo_stats']!r}")

    def test_the_legacy_outdated_flag_is_not_counted_open(self, imported):
        """`outdated=true` is a second, flag-based ended marker — not an open issue.

        The DEFAULT family composes BOTH arms: the status WORD and the legacy
        `outdated` FLAG. The word is pinned by
        `test_a_word_the_ended_read_hides_is_not_counted_open`; the flag is a
        different writer and a different conjunct, so it needs its own row
        (#16155 review C, P3). `invalidate_point` sets the flag and leaves status
        untouched, so a flag-only row is the shape it produces.
        """
        from tortoise import github_map
        sdk = imported
        proj = sdk._get_proj()
        obj = github_map.issue_to_object(
            gh_issue(14, title="Flag-ended issue", repo="acme/legacy"),
            "acme/legacy")
        obj["outdated"] = True            # the flag arm; `status` left absent
        proj.apply(obj)
        row = proj.g.ro_query(
            "MATCH (o:Object {id:'github-issue-acme/legacy-14'}) "
            "RETURN o.status, o.outdated").result_set[0]
        assert row[0] is None and bool(row[1]) is True, (
            f"precondition: the FLAG is the only ended marker, got {row!r}")

        result = sdk._issue_insight(title="anything", repo="acme/legacy")

        assert result["repo_stats"] == {
            "repo": "acme/legacy", "prior_issues": 1, "open": 0}, (
            "an `outdated=true` row is ended to the ended read, so it cannot be "
            f"OPEN here: {result['repo_stats']!r}")

    def test_a_position_less_open_word_is_still_counted_open(self, imported):
        """The allow-list must not turn a genuine legacy OPEN row into closed.

        The producer maps `in_progress`/`live`/`open` to open, so a pre-S0 row
        carrying one of those words with no position IS open; a conjunction that
        only tested the position would report it closed.
        """
        from tortoise import github_map
        sdk = imported
        proj = sdk._get_proj()
        obj = github_map.issue_to_object(
            gh_issue(10, title="Legacy open issue", repo="acme/legacy"),
            "acme/legacy")
        obj["status"] = "in_progress"    # maps to open in `_STATUS_TO_STATE`
        proj.apply(obj)

        result = sdk._issue_insight(title="anything", repo="acme/legacy")

        assert result["repo_stats"] == {
            "repo": "acme/legacy", "prior_issues": 1, "open": 1}, (
            "a position-less OPEN word is open to the producer too: "
            f"{result['repo_stats']!r}")

    def test_a_word_the_ended_read_hides_is_not_counted_open(self, imported):
        """`outdated` ends a record for `ended.py`, so it cannot be OPEN here.

        This pins the VOCABULARY half: `open` composes `live._terminal_excluded`
        with its DEFAULT family, which is the De Morgan dual of `ended.py`'s
        `live._terminal_expression` (#13034). A POSITIONED row carrying
        `status='outdated'` is reachable through the props door
        (`update_knowledge(id, status=…)` relays props unchanged), and under the
        Object read-leg vocabulary it was CURRENT to this read and ENDED to the
        ended read — the same record in both populations, the defect
        `commitments.py` records as a review finding (#16155 review C).
        """
        from tortoise import github_map
        sdk = imported
        proj = sdk._get_proj()
        obj = github_map.issue_to_object(
            gh_issue(11, title="Ended-by-word issue", repo="acme/legacy"),
            "acme/legacy")
        # a LIVE position (so the position axis does NOT end it) plus a word the
        # ended read hides — only the vocabulary can exclude this row
        obj["status"] = "outdated"
        obj["pipelineSlot"] = "active"
        obj["isClosed"] = False
        proj.apply(obj)
        row = proj.g.ro_query(
            "MATCH (o:Object {id:'github-issue-acme/legacy-11'}) "
            "RETURN o.pipelineSlot, o.isClosed, o.status").result_set[0]
        assert row[0] == "active" and bool(row[1]) is False, (
            f"precondition: the position must be LIVE, got {row!r}")

        result = sdk._issue_insight(title="anything", repo="acme/legacy")

        assert result["repo_stats"] == {
            "repo": "acme/legacy", "prior_issues": 1, "open": 0}, (
            "a word `ended.py` hides is not OPEN here: "
            f"{result['repo_stats']!r}")

    def test_a_falsy_isclosed_marker_is_not_a_position(self, imported):
        """`isClosed=false` is NOT "has a position" — the stage is.

        The props door relays `isClosed` unchanged, so a row can carry a stored
        `False` with no stage at all. The indexer's own reader tests the STAGE
        (`stage_id`/`slot`) for "has a position" and states why the marker cannot
        serve: "a stored `False` carries the SAME position answer as an absent
        value". An `isClosed IS NOT NULL` conjunct therefore skipped the legacy
        word for exactly those rows and answered OPEN where the producer answers
        `closed` (#16155 review C, P3).
        """
        from tortoise import github_map
        sdk = imported
        proj = sdk._get_proj()
        obj = github_map.issue_to_object(
            gh_issue(12, title="Props-door closed issue", repo="acme/legacy"),
            "acme/legacy")
        obj["status"] = "completed"      # the legacy CLOSED word
        obj["isClosed"] = False          # a falsy marker, no stage
        proj.apply(obj)
        row = proj.g.ro_query(
            "MATCH (o:Object {id:'github-issue-acme/legacy-12'}) "
            "RETURN o.pipelineSlot, o.pipelineStageId, o.isClosed").result_set[0]
        assert row[0] is None and row[1] is None, (
            f"precondition: no stage position at all, got {row!r}")

        result = sdk._issue_insight(title="anything", repo="acme/legacy")

        assert result["repo_stats"] == {
            "repo": "acme/legacy", "prior_issues": 1, "open": 0}, (
            "a falsy marker is not a position, so the legacy CLOSED word still "
            f"decides: {result['repo_stats']!r}")

    def test_a_reopened_pre_s0_row_is_not_counted_closed(self, imported):
        """The lifecycle WORD is a fallback, never an override of the position.

        A pre-S0 row keeps `status='completed'` after a reopen folds the POSITION
        axis (`active`/`isClosed=false`). The indexer's own reader answers from the
        position where the row has one, so this read must too — otherwise a
        reopened issue is reported closed for ever (#16155 review C).
        """
        from tortoise import github_map
        sdk = imported
        proj = sdk._get_proj()
        issue = gh_issue(8, title="Reopened old issue", repo="acme/legacy")
        obj = github_map.issue_to_object(issue, "acme/legacy")
        obj["status"] = "completed"      # the pre-#11824-S0 shape
        proj.apply(obj)
        proj.apply(github_map.issue_to_event(issue, "acme/legacy",
                                             previous_state="closed"))
        position = proj.g.ro_query(
            "MATCH (o:Object {id:'github-issue-acme/legacy-8'}) "
            "RETURN o.pipelineSlot, o.isClosed").result_set[0]
        assert position[0] != "terminal" and bool(position[1]) is False, (
            f"precondition: the reopen must fold a LIVE position, got {position!r}")

        result = sdk._issue_insight(title="Reopened old issue", repo="acme/legacy")

        assert result["repo_stats"] == {
            "repo": "acme/legacy", "prior_issues": 1, "open": 1}, (
            "the position axis wins over the leftover legacy word")


class TestTheLedgerSeesOnlyRealReads:
    """#7983: an internal population scan is not usage; a served hit is.

    Replaces the deleted source census in `tests/test_read_ledger.py`
    (`test_the_internal_readers_pass_record_reads_false`, which pinned
    `len(sites) >= 10` in `sdk.py`). That test constrained HOW the readers are
    built — it reddened when #16155 removed the dead observation query — while
    the claim it stood for is about OUTCOMES: an internal population scan or a
    candidate pool must not inflate the hot fraction, and a row the caller is
    actually served must. This measures both through the ledger itself.
    """

    def test_internal_readers_do_not_inflate_usage_but_a_served_hit_counts(
            self, imported, tmp_path, monkeypatch):
        import json

        ledger = tmp_path / "read-ledger.jsonl"
        monkeypatch.setenv("TORTOISE_READ_LEDGER", "1")
        monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(ledger))
        sdk = imported
        decision = sdk._create_point(
            kind="decision",
            content="decision: login crashes come from stale refresh tokens")

        def read_events() -> list[dict]:
            if not ledger.exists():
                return []
            return [event for event in map(json.loads,
                                           ledger.read_text().splitlines())
                    if event.get("event") == "read"]

        # (a) A query that matches NO Point still runs BOTH internal stages: the
        # repo aggregate (2 imported issues) and the candidate pool — plus, after
        # #16172, the RETAINED-observation scan, which is the other internal
        # population read. None is usage, so the ledger must record no read.
        _legacy_observation(sdk, "acme/widget", 99,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        unrelated = sdk._issue_insight(title="xylophone quokka", repo="acme/widget")
        assert unrelated["repo_stats"]["prior_issues"] == 3, (
            "precondition: the repo aggregate AND the retained scan RAN (2 current "
            f"+ 1 retained) — got {unrelated['repo_stats']!r}")
        assert read_events() == [], (
            "an internal population scan is not a read of the caller's rows: "
            f"{read_events()!r}")

        # (b) The SAME graph, a query the caller is SERVED an answer for: the
        # surviving hit IS usage, and it is recorded exactly once (the wider
        # candidate pool that produced it is not).
        served = sdk._issue_insight(title="Login crashes after refresh",
                                    repo="acme/widget")
        assert served["data_points"], served["data_points"]
        keys = [event.get("key") for event in read_events()]
        assert keys == [decision["id"]], (
            "exactly the served hit is recorded — the pool that produced it is "
            f"not usage, got {keys!r}")


class TestScoping:
    def test_no_cross_repo_bleed(self, imported):
        """`acme/widget` must not match `acme/widgets` (the import-ID repository is bound whole)."""
        sdk = imported

        widget = sdk._issue_insight(title="anything", repo="acme/widget")
        widgets = sdk._issue_insight(title="anything", repo="acme/widgets")

        _assert_recognized(widget, "acme/widget", prior=2, open_=1)
        _assert_recognized(widgets, "acme/widgets", prior=1, open_=1)

    def test_an_unindexed_repo_still_fails_closed(self, imported):
        result = imported._issue_insight(title="anything", repo="acme/nothing")

        assert result["repo_not_indexed"] is True
        assert result["repo_stats"] is None
        assert result["no_prior_knowledge"] is False   # the graph is not empty

    def test_an_empty_graph_still_says_so(self, sdk):
        result = sdk._issue_insight(title="anything", repo="acme/widget")

        assert result["no_prior_knowledge"] is True
        assert result["has_prior"] is False
        assert "no prior knowledge" in result["insight"]

    def test_a_trailing_slash_repo_is_normalised_not_an_absence_claim(
            self, imported):
        """The caller's normalisation is part of the contract.

        `repo_key = (repo or "").strip().rstrip("/")` — named in the plan's Wiring
        row ("Preserve caller normalization … blank repository behavior"). Without
        the trailing-slash strip an indexed repository reads as unindexed.
        """
        _assert_recognized(
            imported._issue_insight(title="anything", repo="acme/widget/"),
            "acme/widget", prior=2, open_=1)

    def test_a_blank_repo_is_not_an_absence_claim(self, imported):
        """A blank-but-truthy `repo` must not report a stage that never ran."""
        result = imported._issue_insight(title="anything", repo="   ")

        assert result["repo_stats"] is None
        assert result["repo_not_indexed"] is False, (
            "a blank repo runs no repo stage — reporting `repo_not_indexed` over "
            "it is a fabricated zero")
        assert "tortoise_manage_sources" not in result["insight"]

    def test_a_fault_in_the_repo_read_is_not_an_absence_claim(
            self, imported, monkeypatch):
        """#8447/#12378 — an unread store is never reported as "no issues"."""
        sdk = imported

        real_helper = sdk._issue_insight_repo_issues

        def _boom(*args, **kwargs):
            raise RuntimeError("graph down")

        monkeypatch.setattr(sdk, "_issue_insight_repo_issues", _boom)

        with pytest.raises(RuntimeError):
            sdk._issue_insight(title="anything", repo="acme/widget")

        import tortoise.mcp_server as ms
        monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
        result = ms.tortoise_issue_insight(title="anything", repo="acme/widget")

        assert isinstance(result, dict)
        assert result.get("error"), (
            f"a failed read must surface as an error, not an absence claim: {result!r}")
        assert "repo_not_indexed" not in result
        assert "no_prior_knowledge" not in result

        # ⛔ AND INSIDE the helper, at the retained query the #16172 union added:
        # a fault there must propagate, never be caught into an empty retained
        # population — which would report a legacy-only graph as `repo_not_indexed`
        # and advise setup over a store it could not read.
        monkeypatch.setattr(sdk, "_issue_insight_repo_issues", real_helper)
        _legacy_observation(sdk, "acme/legacy", 1,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        proj = sdk._get_proj()
        real_ro_query = proj._ro_query

        def failing_retained(cypher, params=None):
            if (params or {}).get("point_kind"):
                raise RuntimeError("retained store down")
            return real_ro_query(cypher, params=params)

        monkeypatch.setattr(proj, "_ro_query", failing_retained)

        with pytest.raises(RuntimeError):
            sdk._issue_insight(title="anything", repo="acme/legacy")

        monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
        faulted = ms.tortoise_issue_insight(title="anything", repo="acme/legacy")
        assert faulted.get("error"), (
            "a failed RETAINED read must surface as an error, not an absence "
            f"claim: {faulted!r}")
        assert "repo_not_indexed" not in faulted
        assert "tortoise_manage_sources" not in str(faulted), (
            "the error envelope must not carry the setup advice either")

        # ⛔ …and at the CURRENT-object read (the identity query, keyed by its
        # `id_prefix` parameter). A fault there must propagate too, never be
        # caught into a zero that advises setup.
        monkeypatch.setattr(proj, "_ro_query", real_ro_query)
        _import_issues(sdk, "acme/current-fault", [
            gh_issue(1, title="Populated current repo", repo="acme/current-fault")])

        def failing_current(cypher, params=None):
            if (params or {}).get("id_prefix"):
                raise RuntimeError("current-object store down")
            return real_ro_query(cypher, params=params)

        monkeypatch.setattr(proj, "_ro_query", failing_current)
        with pytest.raises(RuntimeError):
            sdk._issue_insight(title="anything", repo="acme/current-fault")
        faulted_current = ms.tortoise_issue_insight(
            title="anything", repo="acme/current-fault")
        assert faulted_current.get("error"), (
            "a failed CURRENT-object read must surface as an error, not an "
            f"absence claim: {faulted_current!r}")
        assert "repo_not_indexed" not in faulted_current
        assert "tortoise_manage_sources" not in str(faulted_current), (
            "the error envelope must not carry the setup advice either")

        # ⛔ …and the same fault IN THE RETAINED BRANCH of the reader (#16206
        # review B): when retained rows exist, the current Objects are read as
        # identities (`RETURN o.id, (...) AS is_open`) instead of through the
        # aggregate shortcut. Seed overlapping history so THIS read is the one
        # that fails, and prove the mixed answer before and after.
        monkeypatch.setattr(proj, "_ro_query", real_ro_query)
        repo = "acme/current-identity-fault"
        _legacy_observation(
            sdk, repo, 101,
            content=f"[{repo}] Issue 101\n\nRetained open login crash.",
            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(
            sdk, repo, 102,
            content=f"[{repo}] Issue 102\n\nRetained open stylesheet overflow.",
            created_at="2025-01-01T00:00:00.000000+00:00")
        _import_issues(sdk, repo, [
            gh_issue(101, state="closed", title="Old issue 101", repo=repo,
                     closed_at="2026-12-01T00:00:00Z")])
        assert _live_observation_rows(sdk, repo) == 2, (
            "precondition: the retained rows must be present so the helper "
            "takes the per-identity current-object read, not the aggregate")
        assert _repo_stats(sdk, repo) == {
            "repo": repo, "prior_issues": 2, "open": 1}, (
            "precondition: two retained open issues beside a matching current "
            "closed copy are 2 prior / 1 open")

        monkeypatch.setattr(proj, "_ro_query", failing_current)
        with pytest.raises(RuntimeError):
            sdk._issue_insight(title="anything", repo=repo)

        bound_error = ms.tortoise_issue_insight(title="anything", repo=repo)
        assert bound_error.get("error"), (
            "a failed CURRENT-IDENTITY read beside retained rows must surface "
            f"as an error, not a partial or empty answer: {bound_error!r}")
        assert "repo_not_indexed" not in bound_error
        assert "no_prior_knowledge" not in bound_error
        assert "has_prior" not in bound_error
        assert "repo_stats" not in bound_error
        assert "data_points" not in bound_error
        assert "truncated" not in bound_error
        assert "insight" not in bound_error
        assert "tortoise_manage_sources" not in str(bound_error), (
            "the error envelope must not carry setup advice")
        assert "prior_issues" not in str(bound_error), (
            "the error envelope must not carry partial issue counts")

        monkeypatch.setattr(proj, "_ro_query", real_ro_query)
        assert _repo_stats(sdk, repo) == {
            "repo": repo, "prior_issues": 2, "open": 1}, (
            "restoring the current read must return the original mixed answer")


# ── #16172 — the pre-#1714 importer's observation Points ARE prior issues ────
#
# The old importer (#1725's "unkeyed observation" population) minted a
# `Point(pointKind='observation')` per fetched item with
# `{source:'github', github_url, github_repo, github_state, github_number}` — it
# stored EDITS as distinct rows and, because GitHub's issues feed embeds pull
# requests, it stored those too.  #16155's replacement read counts `:Object`
# rows only, so a graph holding just that history reads as unindexed and is told
# to run whole-source setup that was already satisfied.
#
# Owner decision (#16172): ONE result per imported GitHub issue, per repository
# and graph, from the union of the current Objects and the RETAINED older
# imports.  A current record is authoritative on overlap; an old-only issue
# supplies its own last unambiguous imported state.  History is never rewritten.

LEGACY_STATE_OPEN = "open"
LEGACY_STATE_CLOSED = "closed"


def _legacy_observation(sdk, repo: str, number: int | str, *,
                        state: str = LEGACY_STATE_OPEN,
                        content: str | None = None,
                        url: str | None = None,
                        created_at: str | None = None,
                        status: str | None = None,
                        source: str = "github") -> str:
    """Store one row with the historical writer's exact property shape.

    `status` is the row's Point lifecycle status (a SUPERSEDED observation is a
    retired revision of the same issue, not a second issue); `created_at` is
    supplied in the CREATE property map (the Point helper accepts it — no
    post-write mutation), and `source` likewise defaults to the historical
    GitHub value but can be another producer for exclusion controls. `number`
    is deliberately not narrowed to `int`: a props-door write can carry
    anything, and the read must treat a number it cannot parse as uncertainty
    rather than drop the row.

    Import times use the WRITER's format (`…+00:00`, `_now_iso`) for realistic
    stamps. The read PARSES each stamp into an instant (`datetime.fromisoformat`),
    so a `Z`, an `+00:00` and an offset spelling all compare by the instant they
    name — and two spellings of one instant are a tie, not an ordering.
    """
    props = {
        "source": source,
        "github_url": url or f"https://github.com/{repo}/issues/{number}",
        "github_repo": repo,
        "github_state": state,
        "github_number": number,
    }
    if status:
        props["status"] = status
    if created_at is not None:
        props["createdAt"] = created_at
    point = sdk._create_point(
        kind="observation",
        # the historical writer's content shape: ``[{repo}] {title}\n\n{body}``
        content=content or f"[{repo}] Issue {number}\n\n",
        authoredBy="github-indexer", props=props)
    if created_at is not None or source != "github":
        stored = sdk._get_proj().g.ro_query(
            "MATCH (p:Point {id:$id}) RETURN p.createdAt, p.source",
            params={"id": point["id"]}).result_set
        assert stored, "precondition: the supplied observation must exist"
        if created_at is not None:
            assert stored[0][0] == created_at, (
                "precondition: the supplied import clock must survive in the "
                f"CREATE property map, got {stored[0][0]!r} for {created_at!r}")
        if source != "github":
            assert stored[0][1] == source, (
                "precondition: the supplied non-GitHub source must survive in "
                f"the CREATE property map, got {stored[0][1]!r} for {source!r}")
    return point["id"]


def _live_observation_rows(sdk, repo: str) -> int:
    """How many LIVE retained observation rows the graph holds for `repo`.

    A fixture PRECONDITION, because the write path's paraphrase resolver can FOLD
    a re-written revision onto the existing point when the two contents are too
    close. That would silently turn a two-revision fixture into a one-revision
    one, and the ordering assertions below would then pass for the wrong reason —
    so the fixtures use distinct bodies (what the historical writer stored was
    title + body, and an edit is a body change) and this count is asserted.
    """
    rows = sdk._get_proj().g.ro_query(
        "MATCH (p:Point) WHERE p.pointKind = 'observation' "
        "AND p.github_repo = $repo AND (p.status IS NULL OR p.status = 'live') "
        "RETURN count(p)", params={"repo": repo}).result_set
    return int(rows[0][0]) if rows else 0


def _repo_stats(sdk, repo: str) -> dict:
    return sdk._issue_insight(title="anything at all", repo=repo)["repo_stats"]


def _manual_issue_lookalike(sdk, repo: str, number: int, *,
                            name: str | None = None) -> dict:
    """A MANUAL pm:issue Object with a display name like an imported issue.

    Created through the public SDK door, so its id is minted by the entity
    writer — never the GitHub importer's `github-issue-{repo}-{n}` id. Read-only
    lookup must ignore it and leave it intact (#16178).
    """
    result = sdk.create_entity(
        "object", name=name or f"{repo}#{number}", objectKind="pm:issue")
    return result["node"]


def _object_with_id(sdk, repo: str, number: int, obj_id: str, *,
                    name: str | None = None, state: str = "open") -> dict:
    """Store one pm:issue Object with a caller-supplied (possibly invalid) id.

    Uses the producer's mapper + the projection fold (never a raw graph write) so
    the fixture is a real Object of the same kind, differing only in its id.
    """
    from tortoise import github_map
    obj = github_map.issue_to_object(
        gh_issue(number, state=state, title=f"Object {obj_id}", repo=repo), repo)
    assert obj is not None
    obj["id"] = obj_id
    if name is not None:
        obj["name"] = name
    sdk._get_proj().apply(obj)
    return obj


class TestRetainedImportsArePriorIssues:
    def test_a_graph_holding_only_retained_imports_is_recognized(self, sdk):
        """The field state: two old issues (one edited and since closed) and nothing else.

        The population is the one the OLD importer left — an edited issue is two
        rows for one number, a retired row is a revision rather than an issue, and
        the issues feed's pull requests are not issues at all.

        ⛔ The edit CHANGES STATE (`open` imported first, `closed` imported later),
        which is what makes the "last unambiguous import time decides" rule visible:
        an oldest-wins pick answers `open=2` here. And #102 proves the other
        direction — its only later revision is RETIRED, so the surviving `open`
        revision still decides the status.
        """
        _legacy_observation(sdk, "acme/legacy", 101,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(  # the same issue, edited and closed at the later import
            sdk, "acme/legacy", 101, state=LEGACY_STATE_CLOSED,
            content="[acme/legacy] Issue 101\n\nRetitled: the refresh path was "
                    "hardened and the report was closed.",
            created_at="2025-01-02T00:00:00.000000+00:00")
        _legacy_observation(sdk, "acme/legacy", 102,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(  # a later revision the graph RETIRED (superseded)
            sdk, "acme/legacy", 102, state=LEGACY_STATE_CLOSED,
            content="[acme/legacy] Issue 102\n\nResolved upstream by the "
                    "stylesheet rollback.", status="superseded",
            created_at="2025-01-03T00:00:00.000000+00:00")
        _legacy_observation(  # the issues feed embeds pull requests
            sdk, "acme/legacy", 104,
            url="https://github.com/acme/legacy/pull/104",
            created_at="2025-01-01T00:00:00.000000+00:00")
        # A repository whose WHOLE retained history is closed is still prior
        # knowledge — dropping closed rows would tell it to run setup again.
        _legacy_observation(sdk, "acme/closed-only", 5, state=LEGACY_STATE_CLOSED,
                            created_at="2025-01-01T00:00:00.000000+00:00")

        assert _live_observation_rows(sdk, "acme/legacy") == 4, (
            "precondition: two revisions of #101 (one row folded away would make "
            "the ordering arm untested), #102 and the pull-request row are live; "
            "only the superseded revision is not")

        result = sdk._issue_insight(title="anything at all", repo="acme/legacy")
        _assert_recognized(result, "acme/legacy", prior=2, open_=1)

        closed_only = sdk._issue_insight(title="anything at all",
                                         repo="acme/closed-only")
        _assert_recognized(closed_only, "acme/closed-only", prior=1, open_=0)

    def test_the_current_record_is_authoritative_on_overlap(self, sdk):
        """Close → reopen → add, over the same retained history.

        Before the current import: two prior, two open — over the plan's JOURNEY
        population, not a bare one (an edit that stays open, a retired revision and
        a pull request all present beside the two issues).  Closing #101 with the
        CURRENT importer must not add a second result for it — the current record
        decides its own status — and the surviving old-only issue is still
        counted.  A reopen and a genuinely new current issue then move both counts.
        """
        _legacy_observation(sdk, "acme/legacy", 101, created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(  # the same issue, edited (retitled) — still open
            sdk, "acme/legacy", 101,
            content="[acme/legacy] Issue 101\n\nRetitled: refresh token rotation, "
                    "not the login form.",
            created_at="2025-01-02T00:00:00.000000+00:00")
        _legacy_observation(sdk, "acme/legacy", 102, created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(  # a later revision the graph RETIRED, not live state
            sdk, "acme/legacy", 102, state=LEGACY_STATE_CLOSED,
            content="[acme/legacy] Issue 102\n\nResolved upstream by the "
                    "stylesheet rollback.", status="superseded",
            created_at="2025-01-03T00:00:00.000000+00:00")
        _legacy_observation(  # the issues feed embeds pull requests
            sdk, "acme/legacy", 104,
            url="https://github.com/acme/legacy/pull/104", created_at="2025-01-01T00:00:00.000000+00:00")
        assert _live_observation_rows(sdk, "acme/legacy") == 4, (
            "precondition: the edit is a second row for #101; #102 and the "
            "pull-request row are live; the retired revision is not")
        assert _repo_stats(sdk, "acme/legacy") == {
            "repo": "acme/legacy", "prior_issues": 2, "open": 2}

        _import_issues(sdk, "acme/legacy", [
            gh_issue(101, state="closed", title="Old issue 101",
                     repo="acme/legacy", closed_at="2026-12-01T00:00:00Z")])

        assert _repo_stats(sdk, "acme/legacy") == {
            "repo": "acme/legacy", "prior_issues": 2, "open": 1}, (
            "the current closed copy must decide #101's status AND not be "
            "counted as a second issue")

        _import_issues(sdk, "acme/legacy", [
            gh_issue(101, state="open", title="Old issue 101",
                     repo="acme/legacy")])

        assert _repo_stats(sdk, "acme/legacy") == {
            "repo": "acme/legacy", "prior_issues": 2, "open": 2}, (
            "a reopened current record must read open")

        _import_issues(sdk, "acme/legacy", [
            gh_issue(101, title="Old issue 101", repo="acme/legacy"),
            gh_issue(103, title="A brand new issue", repo="acme/legacy")])

        assert _repo_stats(sdk, "acme/legacy") == {
            "repo": "acme/legacy", "prior_issues": 3, "open": 3}

        # The identity branch's lifecycle answer must honour the legacy WORD for a
        # position-less current row too — not only a folded position (the one
        # `open_clause` is shared by both reads, so the two can never drift).
        from tortoise import github_map
        proj = sdk._get_proj()
        stale = github_map.issue_to_object(
            gh_issue(109, title="Old closed issue", repo="acme/legacy"),
            "acme/legacy")
        stale["status"] = "completed"      # pre-S0 shape: word only, no position
        proj.apply(stale)
        assert proj.g.ro_query(
            "MATCH (o:Object {id:'github-issue-acme/legacy-109'}) "
            "RETURN o.pipelineSlot").result_set[0][0] is None, (
            "precondition: a legacy row carries NO position")
        assert _repo_stats(sdk, "acme/legacy") == {
            "repo": "acme/legacy", "prior_issues": 4, "open": 3}, (
            "a position-less current row with the legacy CLOSED word counts as "
            "prior and NOT open on the union branch")

    def test_retained_imports_do_not_bleed_across_repositories_or_graphs(
            self, sdk, tmp_path):
        """Identity is (graph, repository, number) — never the number alone.

        The neighbour deliberately holds BOTH the same number as this repository
        (#101, the plan's cross-repository cross-check) and one this repository
        does not have (#103). The shared number proves the identity is not
        graph-global; the extra one is what makes a prefix- or repository-blind
        match VISIBLE — under such a match #103 carries the NEIGHBOUR's URL, so it
        is unattributable for this repository and the read refuses (a raise, not a
        count), where a same-number-only fixture would hide the defect entirely.
        """
        _legacy_observation(sdk, "acme/legacy", 101,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(sdk, "acme/legacy", 102,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(sdk, "acme/legacy2", 101,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(sdk, "acme/legacy2", 103,
                            created_at="2025-01-01T00:00:00.000000+00:00")

        assert _repo_stats(sdk, "acme/legacy") == {
            "repo": "acme/legacy", "prior_issues": 2, "open": 2}, (
            "acme/legacy2 holds a number this repository lacks (#103); a "
            "prefix- or repository-blind match makes it unattributable here, "
            "which the read must refuse rather than count")
        assert _repo_stats(sdk, "acme/legacy2") == {
            "repo": "acme/legacy2", "prior_issues": 2, "open": 2}, (
            "the same number in two repositories is two issues, one per repository")

        # A different GRAPH in the same store, holding its OWN history for the SAME
        # repository: the read is bound to the caller's graph, so each answer comes
        # from its own population. (An empty second graph would only prove the
        # fixture picks a new namespace.)
        other = _sdk(tmp_path)
        # the SAME number as the first graph holds (#101, the plan's cross-graph
        # cross-check) plus one it does not (#201), so a graph-blind read would
        # both merge #101's two histories and import #201.
        _legacy_observation(other, "acme/legacy", 101,
                            state=LEGACY_STATE_CLOSED,
                            content="[acme/legacy] Issue 101\n\nClosed in this graph.",
                            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(other, "acme/legacy", 201,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        assert _repo_stats(other, "acme/legacy") == {
            "repo": "acme/legacy", "prior_issues": 2, "open": 1}, (
            "the second graph answers from its OWN history: #101 is CLOSED here "
            "and #201 exists only here")
        assert _repo_stats(sdk, "acme/legacy") == {
            "repo": "acme/legacy", "prior_issues": 2, "open": 2}, (
            "and the first graph's answer is unchanged by the second's history")

    def test_unattributable_retained_imports_are_not_an_absence_claim(
            self, sdk, monkeypatch):
        """A row this repo owns but cannot attribute is UNCERTAINTY, not zero.

        The repository property matches but the row cannot be attributed to an
        issue identity, so the answer it might change is the count. The read must
        take the existing unavailable path rather than report a proven zero and
        advise setup.

        ⛔ ONE REPOSITORY PER DOOR. Three shapes reach the refusal, and each alone
        would otherwise become a silently smaller population; over ONE repository
        any single door firing would satisfy a shared assertion, so two of the
        three could be deleted with the suite still green (measured). Each door
        therefore gets its own repository and its own assertion.
        """
        doors = {
            "acme/url-door": dict(
                number=105,
                url="https://github.com/acme/url-door/issues/106"),
            "acme/number-door": dict(
                number="not-a-number",
                content="[acme/number-door] Issue with no usable number"),
            "acme/state-door": dict(number=108, state="merged"),
            # ⛔ `int()` is LOSSY: a float, a bool or a zero would mint an
            # identity from a number that is not one, and count the row whenever
            # the URL happened to name the truncated integer. The URL is spelled
            # to match the truncated value, so only a strict identity rejects it.
            "acme/float-door": dict(
                number=7.5,
                url="https://github.com/acme/float-door/issues/7"),
            "acme/bool-door": dict(
                number=True,
                url="https://github.com/acme/bool-door/issues/1"),
            "acme/zero-door": dict(
                number=0, url="https://github.com/acme/zero-door/issues/0"),
            # ⛔ RETAINED github_number values reach Python's validator without
            # a Cypher pre-filter (the Object id path has one; this population
            # does not). These standalone rows carry their CORRESPONDING issue
            # URL, so a validator that ACCEPTS the malformed spelling verbatim
            # is rejected only by the canonical-number rule — but they do NOT
            # catch an ALIASING validator (`+7`/`7a` -> `7`), because that
            # changes the expected URL to `/issues/7` and the row's own URL
            # then mismatches. The folded beside-genuine rows below carry the
            # genuine `/issues/7` URL and are what discriminate a strict
            # canonical validator from an aliasing one (#16206 review C).
            "acme/pad-door": dict(
                number="007",
                url="https://github.com/acme/pad-door/issues/007"),
            "acme/sign-door": dict(
                number="+7",
                url="https://github.com/acme/sign-door/issues/+7"),
            "acme/trailing-door": dict(
                number="7a",
                url="https://github.com/acme/trailing-door/issues/7a"),
            # Arabic-Indic seven: `str.isdigit()` accepts it and `int("\u0667")`
            # aliases to 7, so only the ASCII-decimal rule rejects it.
            "acme/non-ascii-door": dict(
                number="\u0667",
                url="https://github.com/acme/non-ascii-door/issues/\u0667"),
        }
        for repo, row in doors.items():
            _legacy_observation(sdk, repo, created_at="2025-01-01T00:00:00.000000+00:00", **row)

        for repo in doors:
            with pytest.raises(RuntimeError):
                sdk._issue_insight(title="anything at all", repo=repo)

        # …and it refuses even when VALID issues stand beside the bad row: a
        # partially readable repository is not a smaller population. Invalid
        # historical numbers beside a genuine issue take the SAME unavailable
        # path — they are never folded into the genuine issue or skipped.
        for repo, bad in (
            ("acme/pad-beside", dict(
                number="007",
                url="https://github.com/acme/pad-beside/issues/007")),
            ("acme/non-ascii-beside", dict(
                number="\u0667",
                url="https://github.com/acme/non-ascii-beside/issues/\u0667")),
            ("acme/plus-beside", dict(
                number="+7",
                url="https://github.com/acme/plus-beside/issues/+7")),
            ("acme/trailing-beside", dict(
                number="7a",
                url="https://github.com/acme/trailing-beside/issues/7a")),
            # A naive `int()`, optional-plus strip or leading-digit extractor
            # maps "007", "\u0667", "+7" and "7a" onto 7; with the genuine
            # issue's own /issues/7 URL stored on the bad row, that alias would
            # fold it into issue 7 instead of taking the unavailable path. Only
            # these folded rows discriminate an aliasing validator; the
            # corresponding-URL rows above protect the unavailability outcome.
            ("acme/fold-padded", dict(
                number="007",
                url="https://github.com/acme/fold-padded/issues/7")),
            ("acme/fold-non-ascii", dict(
                number="\u0667",
                url="https://github.com/acme/fold-non-ascii/issues/7")),
            ("acme/fold-plus", dict(
                number="+7",
                url="https://github.com/acme/fold-plus/issues/7")),
            ("acme/fold-trailing", dict(
                number="7a",
                url="https://github.com/acme/fold-trailing/issues/7")),
        ):
            _legacy_observation(sdk, repo, 7,
                                content=f"[{repo}] Issue 7\n\nGenuine open issue.",
                                created_at="2025-01-01T00:00:00.000000+00:00")
            _legacy_observation(sdk, repo,
                                content=f"[{repo}] Bad retained number.",
                                created_at="2025-01-01T00:00:00.000000+00:00", **bad)
            assert _live_observation_rows(sdk, repo) == 2, (
                "precondition: the genuine issue and the invalid row are both "
                "live rows")
            with pytest.raises(RuntimeError):
                sdk._issue_insight(title="anything at all", repo=repo)

        _legacy_observation(sdk, "acme/mixed-door", 1, created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(sdk, "acme/mixed-door", 2,
                            url="https://github.com/acme/mixed-door/issues/999",
                            created_at="2025-01-01T00:00:00.000000+00:00")
        with pytest.raises(RuntimeError):
            sdk._issue_insight(title="anything at all", repo="acme/mixed-door")

        # Legal controls: a canonical positive ASCII decimal — however large — is
        # a valid identity and must not be converted to a Python int (>4300
        # digits raises) or rejected. The ordinary string and int spellings also
        # succeed.
        huge = "9" * 4600
        _legacy_observation(sdk, "acme/oversized", huge,
                            content="[acme/oversized] Issue with a 4600-digit number",
                            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(sdk, "acme/ordinary-string", "101",
                            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(sdk, "acme/ordinary-int", 102,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        assert _repo_stats(sdk, "acme/oversized") == {
            "repo": "acme/oversized", "prior_issues": 1, "open": 1}
        assert _repo_stats(sdk, "acme/ordinary-string") == {
            "repo": "acme/ordinary-string", "prior_issues": 1, "open": 1}
        assert _repo_stats(sdk, "acme/ordinary-int") == {
            "repo": "acme/ordinary-int", "prior_issues": 1, "open": 1}

        # …and the oversized suffix is also safe in the RETAINED-BRANCH
        # current-identity read (the other call site of the Python validator):
        # one retained row beside a current Object whose id carries the same
        # 4600-digit suffix.
        mixed = "acme/oversized-mixed"
        _legacy_observation(sdk, mixed, 1,
                            content="[acme/oversized-mixed] Issue 1\n\nRetained.",
                            created_at="2025-01-01T00:00:00.000000+00:00")
        _object_with_id(sdk, mixed, 2, f"github-issue-{mixed}-{huge}",
                        name=f"{mixed}#huge", state="open")
        assert _repo_stats(sdk, mixed) == {
            "repo": mixed, "prior_issues": 2, "open": 2}, (
            "the retained-branch current-identity read must accept a canonical "
            "4600-digit suffix without converting it to int")

        import tortoise.mcp_server as ms
        monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
        for repo in (
            "acme/url-door", "acme/fold-plus", "acme/fold-trailing",
        ):
            result = ms.tortoise_issue_insight(
                title="anything at all", repo=repo)
            assert result.get("error"), (
                f"{repo}: an attributable-but-inconsistent import must surface "
                f"as an error, never as a count/absence/setup advice: {result!r}")
            assert "repo_not_indexed" not in result
            assert "no_prior_knowledge" not in result
            assert "has_prior" not in result
            assert "repo_stats" not in result
            assert "data_points" not in result
            assert "prior_issues" not in str(result)
            assert "tortoise_manage_sources" not in str(result)

    def test_a_case_only_url_difference_is_the_same_repository(self, sdk):
        """GitHub's owner and repository names are case-insensitive.

        A retained row whose URL differs from the caller's key only in case names
        the SAME repository, issue number and path — it must be recognised (and a
        `/pull/` URL in another case excluded), never turned into a repository-wide
        refusal. Case is the ONLY thing relaxed: the host NAME, the repository, the
        path SEGMENT (`/issues/` vs `/pull/`) and the NUMBER are still required —
        only their letter case is folded.

        Note the asymmetry this does not change: the stored `github_repo` property
        (and the Object's `name` prefix) are still matched EXACTLY — a retained row
        whose `github_repo` differs from the caller's key only in case is not
        selected at all. That is symmetric with the pre-existing Object read and is
        recorded as a residual rather than changed here.
        """
        _legacy_observation(
            sdk, "Ex-Org/Lake", 101,
            url="https://github.com/ex-org/lake/issues/101",
            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(
            sdk, "Ex-Org/Lake", 102,
            url="https://github.com/EX-ORG/LAKE/pull/102",
            content="[Ex-Org/Lake] Issue 102\n\nA pull request, in another case.",
            created_at="2025-01-01T00:00:00.000000+00:00")
        assert _live_observation_rows(sdk, "Ex-Org/Lake") == 2

        assert _repo_stats(sdk, "Ex-Org/Lake") == {
            "repo": "Ex-Org/Lake", "prior_issues": 1, "open": 1}, (
            "a case-only URL difference is the same repository's issue; the "
            "case-variant /pull/ row is excluded as a pull request")

    def test_the_union_is_order_independent(self, sdk):
        """Two revisions of one issue, inserted in OPPOSITE orders, read the same.

        The plan's third surface: "count once regardless of insertion order across
        formats". Both repositories hold the SAME two revisions of #7 — open
        imported first, closed imported second — but one writes them newest-first.
        The rule is "the last unambiguous IMPORT TIME decides", so both must read
        closed; a union whose last row wins (or whose first row wins) reads one of
        them open. Neither row is covered by a current record, so this cannot be
        satisfied without counting the retained population at all.
        """
        closed_body = ("\n\nRetitled: the panel overflowed on resize and was "
                       "fixed by the container patch.")
        open_body = "\n\nLogin crashes on refresh when the token is stale."

        _legacy_observation(  # newest first …
            sdk, "acme/newest-first", 7, state=LEGACY_STATE_CLOSED,
            content="[acme/newest-first] Issue 7" + closed_body, created_at="2025-01-02T00:00:00.000000+00:00")
        _legacy_observation(
            sdk, "acme/newest-first", 7,
            content="[acme/newest-first] Issue 7" + open_body, created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(  # … and oldest first
            sdk, "acme/oldest-first", 7,
            content="[acme/oldest-first] Issue 7" + open_body, created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(
            sdk, "acme/oldest-first", 7, state=LEGACY_STATE_CLOSED,
            content="[acme/oldest-first] Issue 7" + closed_body, created_at="2025-01-02T00:00:00.000000+00:00")

        # ⛔ BOTH POLARITIES of "the last unambiguous import time decides": a
        # closed revision imported FIRST and an open one imported LATER must read
        # OPEN. Without this an `any(revision is closed) -> closed` resolver passes
        # every other fixture in this suite.
        _legacy_observation(sdk, "acme/reopened", 9, state=LEGACY_STATE_CLOSED,
                            content="[acme/reopened] Issue 9\n\nResolved by the "
                                    "refresh patch.", created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(sdk, "acme/reopened", 9,
                            content="[acme/reopened] Issue 9\n\nReopened: the "
                                    "patch regressed on mobile.",
                            created_at="2025-01-02T00:00:00.000000+00:00")
        assert _live_observation_rows(sdk, "acme/reopened") == 2, (
            "precondition: both revisions of #9 are live rows — a folded row "
            "would hide the reopened polarity")

        # … and the ACROSS-FORMAT direction: the current record FIRST, the retained
        # revisions for the same number afterwards. The current record decides.
        _import_issues(sdk, "acme/current-first", [
            gh_issue(7, title="Old issue 7", repo="acme/current-first")])
        # ⛔ …and the retained stamps sit LATER than the record just written, so
        # this leg proves the current record's authority is POSITIONAL, not
        # chronological: a merge that let the latest timestamp win across formats
        # would read #7 CLOSED here. They are derived from the clock, not a
        # calendar literal: a fixed date stops being the later stamp the day the
        # clock passes it, and the leg then passes over the very defect it names
        # (#17983).
        _legacy_observation(sdk, "acme/current-first", 7,
                            content="[acme/current-first] Issue 7" + open_body,
                            created_at=future_iso(ahead=timedelta(days=1)))
        _legacy_observation(sdk, "acme/current-first", 7, state=LEGACY_STATE_CLOSED,
                            content="[acme/current-first] Issue 7" + closed_body,
                            created_at=future_iso(ahead=timedelta(days=2)))

        for repo in ("acme/newest-first", "acme/oldest-first"):
            assert _live_observation_rows(sdk, repo) == 2, (
                f"precondition: both revisions of #7 are live rows in {repo} — a "
                "folded row would make this test unable to discriminate order")
            assert _repo_stats(sdk, repo) == {
                "repo": repo, "prior_issues": 1, "open": 0}, (
                f"the later import decides #7 in either insertion order: {repo}")

        assert _repo_stats(sdk, "acme/current-first") == {
            "repo": "acme/current-first", "prior_issues": 1, "open": 1}, (
            "a current record written BEFORE the retained revisions still decides "
            "#7's status (the retained revision says closed)")

        assert _repo_stats(sdk, "acme/reopened") == {
            "repo": "acme/reopened", "prior_issues": 1, "open": 1}, (
            "a CLOSED revision imported first and an OPEN one imported later must "
            "read open — the last import decides, not any closed revision")

    def test_a_population_above_the_display_limit_is_counted_completely(self, sdk):
        """25 old-only issues — well past `limit` — are counted in full.

        The plan's third surface names "a complete population above a normal display
        limit", and its step 2 forbids a page-size cutoff. `limit` is the DISPLAY
        cap, so a read that leaked it into the population would report 2 here; a
        store-side row cap would report some fraction. The fixture mixes the shapes
        that must not perturb the count: four edits (still open), a retired closed
        revision (must not close its issue) and a pull request (not an issue).
        """
        # ⛔ ORDER MATTERS HERE. The pull request, the retired revision and the
        # four EDITS (the FIRST revision of #1-#4) are written FIRST and the
        # remaining identities LAST, so the tail of the population is pure
        # identity: a store-side cap that truncates it drops issues #20-#25 and
        # `prior_issues` falls. (Written the other way round, a cap at exactly 25 —
        # a plausible page size — truncated only rows de-duplication had already
        # collapsed, returned the correct answer, and the test passed over the very
        # defect it names; measured.) The two non-participating rows below are
        # written after the identities and cost nothing: they are excluded by their
        # own conjuncts, so no cap can use them to hide an identity.
        _legacy_observation(              # a pull request the feed embedded
            sdk, "acme/big", 104, url="https://github.com/acme/big/pull/104",
            created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(              # a retired closed revision of an open issue
            sdk, "acme/big", 5, state=LEGACY_STATE_CLOSED,
            content="[acme/big] Issue 5\n\nResolved upstream by the retry patch.",
            status="superseded", created_at="2025-01-02T00:00:00.000000+00:00")
        for number in (1, 2, 3, 4):        # edits, still open (a body change)
            _legacy_observation(
                sdk, "acme/big", number,
                content=f"[acme/big] Issue {number}\n\nRetitled: the report now "
                        f"names the endpoint that failed.",
                created_at="2025-01-02T00:00:00.000000+00:00")
        # …and the identities, plus two rows that must NOT participate: a Decision
        # that carries github_* properties, and an observation from another SOURCE.
        closed_numbers = {21, 22, 23, 24, 25}
        for number in range(1, 26):
            _legacy_observation(
                sdk, "acme/big", number,
                state=(LEGACY_STATE_CLOSED if number in closed_numbers
                       else LEGACY_STATE_OPEN),
                created_at="2025-01-01T00:00:00.000000+00:00")
        sdk._create_point(                # wrong KIND: not a retained observation
            kind="decision", content="Ship the retry patch on Friday.",
            props={"source": "github", "github_repo": "acme/big",
                   "github_url": "https://github.com/acme/big/issues/999",
                   "github_number": 999, "github_state": "open"})
        _legacy_observation(              # right kind, wrong SOURCE at creation
            sdk, "acme/big", 998, source="slack",
            content="[acme/big] Issue 998\n\nPasted from a Slack thread.")
        slack_row = sdk._get_proj().g.ro_query(
            "MATCH (p:Point) WHERE p.github_number = 998 "
            "RETURN p.source, p.pointKind, p.github_url").result_set
        assert slack_row == [[
            "slack", "observation",
            "https://github.com/acme/big/issues/998"]], (
            "precondition: the supplied non-GitHub source and GitHub URL must "
            f"survive in the CREATE property map, got {slack_row!r}")

        assert _live_observation_rows(sdk, "acme/big") == 31, (
            "precondition: 25 issues + 4 edits + the pull request are live rows, "
            "plus the other-source observation; the retired revision is not")
        assert _repo_stats(sdk, "acme/big") == {
            "repo": "acme/big", "prior_issues": 25, "open": 20}, (
            "every distinct old issue counted once; edits, the retired revision, "
            "the pull request, a Decision carrying github_* properties and an "
            "observation from another source must not move either count")

    def test_a_concurrent_import_cannot_split_the_counts(self, sdk, monkeypatch):
        """An import landing mid-read must not split the population's two answers.

        The plan's third surface names "a timed repository read under a changing
        fixture". Both counts must come from ONE read: two reads are two SNAPSHOTS,
        and an import between them counts one issue as prior and again as open
        (`open > prior`) — or drops a population a live issue just joined, and
        `repo_not_indexed` then advises whole-source setup over a live issue. Both
        shapes are covered here: a repository read through the union (retained rows
        present) and one read through the aggregate shortcut (none).
        """
        _legacy_observation(sdk, "acme/race", 1,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        _import_issues(sdk, "acme/race-current", [
            gh_issue(1, title="Already here", repo="acme/race-current")])

        proj = sdk._get_proj()
        real_ro_query = proj._ro_query
        fired: set[str] = set()

        def racing_ro_query(cypher, params=None):
            rows = real_ro_query(cypher, params=params)
            params = params or {}
            # The OBJECT read is the one carrying the bound import-ID prefix; the
            # retained read carries `repo`. Keying on the parameter keeps this seam
            # independent of the query text (an alias rename is behaviour-preserving).
            id_prefix = str(params.get("id_prefix", ""))
            repo = (id_prefix[len("github-issue-"):-1]
                    if id_prefix.startswith("github-issue-")
                    and id_prefix.endswith("-") else "")
            if repo and repo not in fired:
                fired.add(repo)
                # a current import of an OPEN issue lands right after this snapshot
                _import_issues(sdk, repo, [
                    gh_issue(2, title="Arrives mid-read", repo=repo)])
            return rows

        monkeypatch.setattr(proj, "_ro_query", racing_ro_query)

        mid_read = {}
        for repo in ("acme/race", "acme/race-current"):
            mid_read[repo] = sdk._issue_insight_repo_issues(proj, repo)
            assert repo in fired, (
                f"the injected import never fired for {repo} — the interleaving "
                "this test exists to probe did not happen")
            assert mid_read[repo]["open"] <= mid_read[repo]["prior_issues"], (
                "one issue was counted open twice — the identities and the open "
                f"answer came from different snapshots: {mid_read[repo]}")
            assert mid_read[repo] == {
                "repo": repo, "prior_issues": 1, "open": 1}, (
                "the answer is the snapshot this read took; the concurrent import "
                f"is the next read's business: {mid_read[repo]}")

        # … and the injection really indexed something: the NEXT read sees it. An
        # injection that silently wrote nothing would leave the assertions above
        # satisfied while proving nothing about the interleaving.
        monkeypatch.setattr(proj, "_ro_query", real_ro_query)
        for repo in ("acme/race", "acme/race-current"):
            assert _repo_stats(sdk, repo) == {
                "repo": repo, "prior_issues": 2, "open": 2}, (
                "the injected import did not land — this test would be vacuous: "
                f"{repo}")

    def test_the_read_cost_is_constant_in_the_population_size(self, sdk, monkeypatch):
        """A CONSTANT number of reads, whatever the population — and the shortcut.

        The read promises "CONSTANT in database round trips … no per-issue query, no
        cross-product" (sdk.py), and the plan's third surface forbids "a query per
        issue". A read that issued one query per retained identity would answer the
        counts correctly and be unusable on a real import, so the SHAPE is asserted
        as a COUNT, never as wall clock — the repo's established idiom for exactly
        this question (`tests/test_11928_why_explain_labels.py`: "A one-goal batch
        and a three-goal batch issue the SAME number of queries").

        It also pins that the AGGREGATE SHORTCUT is taken: a repository with no
        retained rows must answer from ONE aggregate row, where reading a name per
        issue would transfer 25.
        """
        _legacy_observation(sdk, "acme/one", 1, created_at="2025-01-01T00:00:00.000000+00:00")
        for number in range(1, 26):
            _legacy_observation(sdk, "acme/many", number, created_at="2025-01-01T00:00:00.000000+00:00")
        _import_issues(sdk, "acme/current-only", [
            gh_issue(number, title=f"Current issue {number}",
                     repo="acme/current-only") for number in range(1, 26)])

        proj = sdk._get_proj()
        real_ro_query = proj._ro_query

        def measure(repo):
            """The repo stage's answer plus the row count of each read it issued."""
            row_counts: list[int] = []

            def counting_ro_query(cypher, params=None):
                result = real_ro_query(cypher, params=params)
                row_counts.append(len(result.result_set))
                return result

            monkeypatch.setattr(proj, "_ro_query", counting_ro_query)
            return sdk._issue_insight_repo_issues(proj, repo), row_counts

        one, one_calls = measure("acme/one")
        many, many_calls = measure("acme/many")
        current, current_calls = measure("acme/current-only")

        assert (one["prior_issues"], one["open"]) == (1, 1)
        assert (many["prior_issues"], many["open"]) == (25, 25)
        assert (current["prior_issues"], current["open"]) == (25, 25)
        assert len(one_calls) == len(many_calls) == len(current_calls), (
            "the repo stage must issue the SAME number of reads whatever the "
            f"population: 1 -> {one_calls}, 25 -> {many_calls}, "
            f"current-only -> {current_calls}")
        assert len(many_calls) <= 2, (
            "…and that constant is the documented small bound, never a query per "
            f"issue: {many_calls}")
        assert current_calls and max(current_calls) <= 1, (
            "a repository with no retained rows must transfer at most ONE row — "
            f"a name-per-issue read would transfer 25: {current_calls}")
        assert one_calls[0] <= 1 and many_calls[0] <= 25, (
            "the retained read must be SCOPED to this repository — its row count "
            "may not grow with another repository's population in the same graph "
            f"(a graph-wide scan filtered in Python returns 26 for both): "
            f"acme/one -> {one_calls}, acme/many -> {many_calls}")

    def test_conflicting_retained_states_are_uncertainty_only_when_uncovered(
            self, sdk):
        """Ambiguous retained history is uncertainty — and the import clock's rules.

        A tie in import time with disagreeing states cannot be resolved, unless a
        CURRENT record covers that identity (which resolves it for ITS own identity
        only). The same test carries the clock's other arms, because they are one
        question — what does a retained row's timestamp prove?: a tie with AGREEING
        states resolves; the stamps are compared as INSTANTS (offset-equivalent
        stamps tie); an unusable stamp with more than one revision is irreconcilable;
        a single revision needs no ordering at all.
        """
        for state, body in ((LEGACY_STATE_OPEN, "Login crashes on refresh."),
                            (LEGACY_STATE_CLOSED, "Retitled: resolved by the patch.")):
            _legacy_observation(
                sdk, "acme/legacy", 107, state=state,
                content=f"[acme/legacy] Issue 107\n\n{body}",
                created_at="2025-01-01T00:00:00.000000+00:00")
        assert _live_observation_rows(sdk, "acme/legacy") == 2, (
            "precondition: two live revisions with a conflicting state — a folded "
            "row would turn the tie into a single row and hide the ambiguity")

        with pytest.raises(RuntimeError):
            sdk._issue_insight(title="anything at all", repo="acme/legacy")

        _import_issues(sdk, "acme/legacy", [
            gh_issue(107, state="closed", title="Old issue 107",
                     repo="acme/legacy", closed_at="2026-12-01T00:00:00Z")])

        assert _repo_stats(sdk, "acme/legacy") == {
            "repo": "acme/legacy", "prior_issues": 1, "open": 0}, (
            "a current record resolves old state ambiguity for its own identity")

        # ⛔ …and ONLY its own identity. A tie on ANOTHER number stays
        # irreconcilable beside a current record for a different one — "any
        # current issue in this repository" is not a licence to guess.
        for state, body in ((LEGACY_STATE_OPEN, "Login crashes on refresh."),
                            (LEGACY_STATE_CLOSED, "Retitled: resolved by the patch.")):
            _legacy_observation(
                sdk, "acme/legacy", 108, state=state,
                content=f"[acme/legacy] Issue 108\n\n{body}",
                created_at="2025-01-01T00:00:00.000000+00:00")
        with pytest.raises(RuntimeError):
            sdk._issue_insight(title="anything at all", repo="acme/legacy")

        # The OTHER half of the same rule: a tie whose states AGREE is not
        # ambiguous — two imports of one open issue at the same instant are one
        # open issue, not an unavailable read.
        for body in ("Login crashes on refresh.",
                     "Retitled: same bug, clearer title."):
            _legacy_observation(
                sdk, "acme/agreeing-tie", 31,
                content=f"[acme/agreeing-tie] Issue 31\n\n{body}",
                created_at="2025-01-01T00:00:00.000000+00:00")
        assert _live_observation_rows(sdk, "acme/agreeing-tie") == 2
        assert _repo_stats(sdk, "acme/agreeing-tie") == {
            "repo": "acme/agreeing-tie", "prior_issues": 1, "open": 1}, (
            "a tie with agreeing states resolves to one issue in that state")

        # ⛔ The import clock is compared as an INSTANT, never as a string.
        # 1. An unusable stamp must not sort above a valid one and decide the
        #    state: with more than one revision the order is undecidable.
        _legacy_observation(sdk, "acme/bad-stamp", 40, created_at="2025-01-01T00:00:00.000000+00:00")
        _legacy_observation(sdk, "acme/bad-stamp", 40, state=LEGACY_STATE_CLOSED,
                            content="[acme/bad-stamp] Issue 40\n\nResolved.",
                            created_at="unknown")
        assert _live_observation_rows(sdk, "acme/bad-stamp") == 2
        with pytest.raises(RuntimeError):
            sdk._issue_insight(title="anything at all", repo="acme/bad-stamp")

        # 2. Two spellings of ONE instant at different offsets are a TIE, so
        #    disagreeing states stay irreconcilable instead of one "winning".
        _legacy_observation(sdk, "acme/offset-tie", 41,
                            content="[acme/offset-tie] Issue 41\n\nStill open.",
                            created_at="2025-01-01T03:00:00.000000+02:00")
        _legacy_observation(sdk, "acme/offset-tie", 41, state=LEGACY_STATE_CLOSED,
                            content="[acme/offset-tie] Issue 41\n\nResolved.",
                            created_at="2025-01-01T01:00:00.000000+00:00")
        assert _live_observation_rows(sdk, "acme/offset-tie") == 2
        with pytest.raises(RuntimeError):
            sdk._issue_insight(title="anything at all", repo="acme/offset-tie")

        # 3. A SINGLE revision needs no order, so an unstamped one is still its
        #    own best evidence.
        _legacy_observation(sdk, "acme/unstamped", 42, created_at="unknown")
        assert _repo_stats(sdk, "acme/unstamped") == {
            "repo": "acme/unstamped", "prior_issues": 1, "open": 1}, (
            "one revision needs no ordering — an unusable stamp is not by itself "
            "an ambiguity")

class TestCurrentIssueIdentity:
    """#16178 identity amendment: a current issue is the shared import ID.

    The earlier reader recognized a current record by its display name
    (`{repo}#{n}`) and a hand-created Object could therefore change a genuine
    count or suppress an older import. Owner decision: the current record is
    identified by the import ID `github-issue-{repo}-{n}` with a canonical
    positive ASCII decimal issue number; manual Objects stay untouched.
    """

    def test_manual_lookalikes_and_invalid_suffixes_are_not_imported_issues(
            self, sdk, monkeypatch):
        """Manual names and malformed id suffixes change neither count nor state.

        A manual-only repository reports no imported issues (and setup advice is
        legitimate over a PROVEN zero), while — beside a genuine closed current
        or older issue 7 — manual twins and malformed import-id suffixes leave
        the count and status untouched and the manual rows preserved. Real
        reopen/close still move the genuine record.
        """
        _import_issues(sdk, "acme/neighbor", [
            gh_issue(1, title="Neighbor issue", repo="acme/neighbor")])

        manual_names = ("acme/manual#7", "acme/manual#07",
                        "acme/manual#7-feedback", "acme/manual#pending")
        manual_rows = [
            _manual_issue_lookalike(sdk, "acme/manual", 7, name=name)
            for name in manual_names
        ]
        assert sdk._issue_insight_repo_issues(sdk._get_proj(), "acme/manual") == {
            "repo": "acme/manual", "prior_issues": 0, "open": 0}
        import tortoise.mcp_server as ms
        monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
        manual_only = ms.tortoise_issue_insight(title="anything", repo="acme/manual")
        assert manual_only["repo_not_indexed"] is True
        assert manual_only["repo_stats"] is None
        preserved = sdk._get_proj().g.ro_query(
            "MATCH (o:Object) WHERE o.id IN $ids RETURN count(o)",
            params={"ids": [row["id"] for row in manual_rows]}).result_set
        assert preserved == [[len(manual_rows)]], (
            "a manual lookalike must never be deleted or rewritten by the read")

        # The same controls beside a GENUINE closed current issue and beside a
        # GENUINE closed older retained issue.
        _import_issues(sdk, "acme/current-genuine", [
            gh_issue(7, state="closed", title="Genuine closed 7",
                     repo="acme/current-genuine",
                     closed_at="2026-12-01T00:00:00Z")])
        assert _repo_stats(sdk, "acme/current-genuine") == {
            "repo": "acme/current-genuine", "prior_issues": 1, "open": 0}
        # Valid reopen and close on the genuine record (before the duplicate
        # display names are introduced).
        _import_issues(sdk, "acme/current-genuine", [
            gh_issue(7, state="open", title="Genuine closed 7",
                     repo="acme/current-genuine")])
        assert _repo_stats(sdk, "acme/current-genuine") == {
            "repo": "acme/current-genuine", "prior_issues": 1, "open": 1}
        _import_issues(sdk, "acme/current-genuine", [
            gh_issue(7, state="closed", title="Genuine closed 7",
                     repo="acme/current-genuine",
                     closed_at="2026-12-02T00:00:00Z")])
        assert _repo_stats(sdk, "acme/current-genuine") == {
            "repo": "acme/current-genuine", "prior_issues": 1, "open": 0}

        _legacy_observation(
            sdk, "acme/older-genuine", 7, state=LEGACY_STATE_CLOSED,
            created_at="2025-01-01T00:00:00.000000+00:00")
        assert _repo_stats(sdk, "acme/older-genuine") == {
            "repo": "acme/older-genuine", "prior_issues": 1, "open": 0}

        bad_suffixes = ("007", "+7", "0", "7-feedback", "7.0", "7_0", "7a",
                        "0" + "9" * 5000)
        for repo in ("acme/current-genuine", "acme/older-genuine"):
            twins = [
                _manual_issue_lookalike(sdk, repo, 7, name=f"{repo}#7"),
                _manual_issue_lookalike(sdk, repo, 7, name=f"{repo}#07"),
                _manual_issue_lookalike(sdk, repo, 7, name=f"{repo}#7-feedback"),
                _manual_issue_lookalike(sdk, repo, 7, name=f"{repo}#pending"),
            ]
            for i, suffix in enumerate(bad_suffixes):
                _object_with_id(
                    sdk, repo, 7, f"github-issue-{repo}-{suffix}",
                    name=f"{repo}#invalid-{i}", state="open")
            assert _repo_stats(sdk, repo) == {
                "repo": repo, "prior_issues": 1, "open": 0}, (
                "manual lookalikes and malformed import-id suffixes must not "
                f"change the genuine issue count/status for {repo}")
            kept = sdk._get_proj().g.ro_query(
                "MATCH (o:Object) WHERE o.id IN $ids RETURN count(o)",
                params={"ids": [row["id"] for row in twins]}).result_set
            assert kept == [[len(twins)]], (
                "the manual Objects must be preserved after the lookup")

    def test_reverse_order_scoping_and_lost_status_follow_persisted_truth(
            self, sdk, tmp_path):
        """Current authority holds in BOTH insertion orders; identity is scoped.

        With both imports present the current record wins once regardless of
        which format was inserted first. Similar repositories ending in digits or
        dashes never bleed, independent graphs stay separate, a closed issue
        beside a same-named manual Object persists its terminal/closed lifecycle
        (#16224), and a genuine imported Object with no terminal/closed state is
        read at its ACTUAL persisted open state — never inferred from the display
        name or from the retained revision.
        """
        # Reverse insertion order: current CLOSED + older OPEN -> 1 prior, 0 open.
        _legacy_observation(
            sdk, "acme/order-retained-first", 7,
            created_at="2025-01-01T00:00:00.000000+00:00")
        _import_issues(sdk, "acme/order-retained-first", [
            gh_issue(7, state="closed", title="Issue 7",
                     repo="acme/order-retained-first",
                     closed_at="2026-12-01T00:00:00Z")])
        _import_issues(sdk, "acme/order-current-first", [
            gh_issue(7, state="closed", title="Issue 7",
                     repo="acme/order-current-first",
                     closed_at="2026-12-01T00:00:00Z")])
        _legacy_observation(
            sdk, "acme/order-current-first", 7,
            created_at="2025-01-01T00:00:00.000000+00:00")
        for repo in ("acme/order-retained-first", "acme/order-current-first"):
            assert _repo_stats(sdk, repo) == {
                "repo": repo, "prior_issues": 1, "open": 0}, (
                "the current record must win once in either insertion order")

        # Repository scope: shared prefixes ending in digits or dashes.
        variants = {
            "acme/widget": ("closed", 0),
            "acme/widget-2": ("open", 1),
            "acme/widget2": ("closed", 0),
            "acme/widget-": ("open", 1),
        }
        for repo, (state, _open) in variants.items():
            _import_issues(sdk, repo, [
                gh_issue(1, state=state, title=f"Issue 1 in {repo}",
                         repo=repo,
                         closed_at=("2026-12-01T00:00:00Z"
                                    if state == "closed" else None))])
        for repo, (_state, open_) in variants.items():
            assert _repo_stats(sdk, repo) == {
                "repo": repo, "prior_issues": 1, "open": open_}, (
                f"identity leaked across similarly named repositories for {repo}")

        # Independent graph: the same repository and number reads its own state.
        other = _sdk(tmp_path)
        _import_issues(other, "acme/widget", [
            gh_issue(1, state="open", title="Issue 1 elsewhere",
                     repo="acme/widget")])
        assert _repo_stats(other, "acme/widget") == {
            "repo": "acme/widget", "prior_issues": 1, "open": 1}
        assert _repo_stats(sdk, "acme/widget") == {
            "repo": "acme/widget", "prior_issues": 1, "open": 0}, (
            "a second graph's history must not change this graph's answer")

        # Same-named manual Object FIRST: the stable-id lifecycle fold (#16224,
        # #16486) targets the imported Object by its canonical id, so the
        # closed GitHub issue now persists its terminal/closed state even
        # though a manual `pm:issue` shares its display name. The reader must
        # report that persisted closed state and leave the manual Object alone.
        repo = "acme/lost-status"
        manual = _manual_issue_lookalike(sdk, repo, 7, name=f"{repo}#7")
        _import_issues(sdk, repo, [
            gh_issue(7, state="closed", title="Issue 7", repo=repo,
                     closed_at="2026-12-01T00:00:00Z")])
        current_id = f"github-issue-{repo}-7"
        rows = sdk._get_proj().g.ro_query(
            "MATCH (o:Object) WHERE o.id IN $ids RETURN o.id, o.name, "
            "o.pipelineSlot, o.isClosed, o.status ORDER BY o.id",
            params={"ids": [manual["id"], current_id]}).result_set
        assert len(rows) == 2, "both the manual and import Objects must exist"
        current = next(row for row in rows if row[0] == current_id)
        assert current[2] == "terminal" and current[3] is True, (
            "the closed GitHub issue must persist its terminal/closed state "
            f"even beside a same-named manual Object — persisted state was "
            f"{current!r}")
        assert _repo_stats(sdk, repo) == {
            "repo": repo, "prior_issues": 1, "open": 0}, (
            "the reader must report the imported issue's persisted closed state "
            "without being confused by the same-named manual Object")
        manual_row = next(row for row in rows if row[0] == manual["id"])
        assert manual_row[1] == f"{repo}#7", (
            "the manual Object must be preserved")
        assert manual_row[2] is None and manual_row[3] is None, (
            "the manual Object's lifecycle must stay untouched by the imported "
            f"issue's close — persisted state was {manual_row!r}")

        # Persisted-truth invariant without the retired writer bug: a genuine
        # import Object whose persisted row has NO terminal/closed state sits
        # beside a same-named manual lookalike and a closed retained upstream
        # observation for the same number. The reader must report the persisted
        # open state truthfully — never infer closed from the display name or
        # from the closed upstream row.
        repo = "acme/persisted-open"
        manual = _manual_issue_lookalike(sdk, repo, 7, name=f"{repo}#7")
        _object_with_id(sdk, repo, 7, f"github-issue-{repo}-7",
                        name=f"{repo}#7", state="open")
        _legacy_observation(sdk, repo, 7, state=LEGACY_STATE_CLOSED,
                            created_at="2025-01-01T00:00:00.000000+00:00")
        current_id = f"github-issue-{repo}-7"
        rows = sdk._get_proj().g.ro_query(
            "MATCH (o:Object) WHERE o.id IN $ids RETURN o.id, o.name, "
            "o.pipelineSlot, o.isClosed, o.status ORDER BY o.id",
            params={"ids": [manual["id"], current_id]}).result_set
        assert len(rows) == 2, "both the manual and import Objects must exist"
        current = next(row for row in rows if row[0] == current_id)
        assert current[2] is None and current[3] is None and current[4] is None, (
            "precondition: the seeded import row has no terminal/closed state — "
            f"persisted state was {current!r}")
        assert _repo_stats(sdk, repo) == {
            "repo": repo, "prior_issues": 1, "open": 1}, (
            "the reader must follow the ACTUAL persisted open state, not infer "
            "closed from the matching display name or the closed upstream row")
        assert any(row[0] == manual["id"] and row[1] == f"{repo}#7"
                   for row in rows), "the manual Object must be preserved"


# ── #16155 — a selected hit survives the graph copy leaving memory ───────────


def _jsonl_events(path, event_name: str) -> list[dict]:
    import json
    if not path.exists():
        return []
    return [
        event for event in map(json.loads, path.read_text().splitlines())
        if event.get("event") == event_name
    ]


class TestRecordOnlySelectedHit:
    """The read-side response boundary: a selected hit is retained.

    The record-only hit is modelled at the candidate boundary (a deterministic
    source returning a real hit shape) while a disposable graph holds the
    visible control; the real record/PG path is exercised by the isolated
    PostgreSQL 16 + pgvector probe recorded with the PR.  Every assertion is
    about the caller-visible reply, preview and delivery credit -- not the
    query text or internal call counts.
    """

    QUERY = "login crashes after refresh"
    REPO = "acme/widget"

    @staticmethod
    def _hit(point_id: str, content: str, *, kind: str = "decision") -> dict:
        return {"id": point_id, "content": content, "point_kind": kind}

    @staticmethod
    def _install_candidates(monkeypatch, sdk, hits, *,
                            incomplete: bool = False, exact: bool = True) -> None:
        from tortoise.truncation import EXACT_KEY

        def _source(query, **kwargs):
            sink = kwargs.get("_truncation_out")
            if sink is not None:
                sink.clear()
                sink["truncated"] = bool(incomplete)
                sink[EXACT_KEY] = bool(exact)
            return [dict(hit) for hit in hits]

        monkeypatch.setattr(sdk, "_tortoise_fts_query", _source)

    @staticmethod
    def _isolate_read_streams(monkeypatch, tmp_path, *, stream_dir=None):
        target = tmp_path if stream_dir is None else tmp_path / stream_dir
        target.mkdir(parents=True, exist_ok=True)
        ledger = target / "read-ledger.jsonl"
        usage = target / "usage-signal.jsonl"
        # Inherited ambient wiring must not outrank or cap this test's own
        # streams: the tenant override wins over the current-organization
        # context var, and a byte bound would stop these per-test files early.
        for name in (
            "TORTOISE_READ_LEDGER_TENANT",
            "TORTOISE_READ_LEDGER_MAX_BYTES",
            "TORTOISE_USAGE_SIGNAL_MAX_BYTES",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("TORTOISE_READ_LEDGER", "1")
        monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(ledger))
        monkeypatch.setenv("TORTOISE_USAGE_SIGNAL", "1")
        monkeypatch.setenv("TORTOISE_USAGE_SIGNAL_PATH", str(usage))
        return ledger, usage

    def test_record_only_hit_preserves_selection_truncation_and_repo_status(
            self, sdk, tmp_path, monkeypatch):
        from tortoise.mcp_auth import _current_org_id
        from tortoise.truncation import TOTAL_AVAILABLE_FIELD, TRUNCATED_FIELD

        ledger, usage = self._isolate_read_streams(monkeypatch, tmp_path)
        q = self.QUERY
        p1 = sdk._create_point(
            kind="decision",
            content="decision: login crashes come from stale refresh tokens",
            dedup=False)
        p2 = sdk._create_point(
            kind="decision",
            content="decision: login crashes are fixed by refresh patch",
            dedup=False)
        hits = [
            self._hit(p1["id"], p1["content"]),
            self._hit(p2["id"], p2["content"]),
            self._hit("rejected-candidate",
                      "decision: xylophone quokka unrelated candidate"),
        ]
        org = "org-16155-r1"
        org_token = _current_org_id.set(org)
        try:
            self._install_candidates(monkeypatch, sdk, hits)
            visible = sdk._issue_insight(title=q, limit=1)
            visible_named = sdk._issue_insight(title=q, repo=self.REPO, limit=1)

            # The existing populated-graph/unindexed-repo behavior is preserved.
            assert visible_named["repo_not_indexed"] is True
            assert "tortoise_manage_sources" in visible_named["insight"]
            assert [dp["content"] for dp in visible_named["data_points"]] == [
                p1["content"]]

            self._install_candidates(
                monkeypatch, sdk, hits, incomplete=True, exact=False)
            visible_incomplete = sdk._issue_insight(title=q, limit=1)

            # Remove ONLY the graph copies, leaving the selection model intact.
            for point_id in (p1["id"], p2["id"]):
                assert sdk.delete_knowledge(point_id) is True
            counts = sdk._get_proj().g.ro_query(
                "MATCH (p:Point) RETURN count(p)").result_set[0][0]
            assert counts == 0, "precondition: both graph copies removed"

            before_reads = _jsonl_events(ledger, "read")
            before_serves = _jsonl_events(usage, "serve")

            self._install_candidates(monkeypatch, sdk, hits)
            cold = sdk._issue_insight(title=q, limit=1)
            cold_named = sdk._issue_insight(title=q, repo=self.REPO, limit=1)
            self._install_candidates(
                monkeypatch, sdk, hits, incomplete=True, exact=False)
            cold_incomplete = sdk._issue_insight(title=q, limit=1)

            compare = ("data_points", "insight", "more_in_graph",
                       TRUNCATED_FIELD, TOTAL_AVAILABLE_FIELD)
            for key in compare:
                assert cold.get(key) == visible.get(key), (
                    f"record-only hit changed {key}: {cold.get(key)!r} != "
                    f"{visible.get(key)!r}")
                assert cold_named.get(key) == visible.get(key), (
                    f"named record-only hit changed {key}: "
                    f"{cold_named.get(key)!r} != {visible.get(key)!r}")
                assert cold_incomplete.get(key) == visible_incomplete.get(key), (
                    f"incomplete record-only hit changed {key}: "
                    f"{cold_incomplete.get(key)!r} != "
                    f"{visible_incomplete.get(key)!r}")

            assert cold["has_prior"] is True
            assert cold["no_prior_knowledge"] is False
            assert cold_named["has_prior"] is True
            assert cold_named["no_prior_knowledge"] is False
            assert cold_named["repo_not_indexed"] is False
            assert cold_named["repo_stats"] is None
            assert "tortoise_manage_sources" not in cold_named["insight"]
            assert "no indexed issues" not in cold_named["insight"]
            assert visible[TRUNCATED_FIELD] is True
            assert visible[TOTAL_AVAILABLE_FIELD] == 2
            assert len(visible["data_points"]) == 1
            assert "xylophone" not in str(visible["data_points"])
            assert "xylophone" not in (visible["more_in_graph"] or "")
            assert "2 graph hit(s)" in visible["insight"]

            new_reads = _jsonl_events(ledger, "read")[len(before_reads):]
            new_serves = _jsonl_events(usage, "serve")[len(before_serves):]
            expected = [(p1["id"], org)] * 3
            assert [(e["key"], e["tenant"]) for e in new_reads] == expected, (
                "only the returned Point must be credited once per rescued "
                f"read: {new_reads!r}")
            assert [(e["key"], e["tenant"]) for e in new_serves] == expected, (
                "only the returned Point must be served once per rescued "
                f"read: {new_serves!r}")
        finally:
            _current_org_id.reset(org_token)

    def test_record_only_rescue_preserves_object_controls_and_fault(self,
                                                                   sdk,
                                                                   tmp_path,
                                                                   monkeypatch):
        from tortoise.truncation import TRUNCATED_FIELD

        self._isolate_read_streams(monkeypatch, tmp_path)
        q = self.QUERY
        hit = sdk._create_point(kind="decision",
                                content="decision: login crashes are refresh tokens",
                                dedup=False)
        selected = [self._hit(hit["id"], hit["content"])]
        # Delete the graph copy so only the candidate boundary supplies it.
        assert sdk.delete_knowledge(hit["id"]) is True
        sdk.create_entity("object", name="unrelated local object")
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Object) RETURN count(o)").result_set[0][0] == 1

        self._install_candidates(monkeypatch, sdk, selected)
        reply = sdk._issue_insight(title=q, repo=self.REPO, limit=1)

        assert reply["repo_not_indexed"] is True, (
            "an unrelated local Object preserves the existing missing-repository "
            "reply; the record-only rescue is only for the old empty branch")
        assert reply["repo_stats"] is None
        assert reply["has_prior"] is True
        assert reply["no_prior_knowledge"] is False
        assert [dp["content"] for dp in reply["data_points"]] == [
            hit["content"]]
        assert "tortoise_manage_sources" in reply["insight"]
        assert reply[TRUNCATED_FIELD] is False

        # A second graph: Object count fault AFTER selection must propagate
        # and must credit nothing.
        fault_dir = tmp_path / "fault"
        fault_dir.mkdir()
        fault_sdk = _sdk(fault_dir)
        ledger, usage = self._isolate_read_streams(
            monkeypatch, tmp_path, stream_dir="fault-streams")
        self._install_candidates(monkeypatch, fault_sdk, selected)
        proj = fault_sdk._get_proj()
        real_ro_query = proj._ro_query

        def _failing_object_count(cypher, params=None):
            # No repo is supplied on this call, so the Object count is the
            # only `_ro_query` after selection; fault it without pinning the
            # Cypher text or counting internal calls.
            raise RuntimeError("object count unavailable")

        monkeypatch.setattr(proj, "_ro_query", _failing_object_count)

        with pytest.raises(RuntimeError, match="object count unavailable"):
            fault_sdk._issue_insight(title=q, limit=1)

        import tortoise.mcp_server as ms
        monkeypatch.setattr(ms, "_get_org_sdk", lambda: fault_sdk)
        failed = ms.tortoise_issue_insight(title=q, limit=1)
        assert isinstance(failed, dict) and failed.get("error"), failed
        assert "repo_not_indexed" not in failed
        assert "no_prior_knowledge" not in failed
        assert _jsonl_events(ledger, "read") == []
        assert _jsonl_events(usage, "serve") == []

        # Restoring the read: a genuinely empty complete read keeps its reply.
        monkeypatch.setattr(proj, "_ro_query", real_ro_query)
        self._install_candidates(monkeypatch, fault_sdk, [])
        empty = fault_sdk._issue_insight(title=q, repo=self.REPO, limit=1)
        assert empty["no_prior_knowledge"] is True
        assert empty["data_points"] == []
        assert "no prior knowledge" in empty["insight"]
        assert _jsonl_events(ledger, "read") == []

    def test_incomplete_zero_object_read_does_not_claim_no_prior_knowledge(
            self, sdk, tmp_path, monkeypatch):
        from tortoise.truncation import TRUNCATED_FIELD

        ledger, _ = self._isolate_read_streams(monkeypatch, tmp_path)

        # (a) A TRUNCATED read that saw zero Objects and zero hits may not claim
        # no prior knowledge — with or without a named repository — and it exits
        # before the served-hit accounting, so it must credit nothing.
        self._install_candidates(monkeypatch, sdk, [],
                                 incomplete=True, exact=False)
        bare = sdk._issue_insight(title=self.QUERY, limit=1)
        assert set(bare) == RESPONSE_KEYS, sorted(set(bare) ^ RESPONSE_KEYS)
        assert bare["no_prior_knowledge"] is False, bare
        assert bare["repo_not_indexed"] is False, bare
        assert bare["has_prior"] is False, bare
        assert bare[TRUNCATED_FIELD] is True, bare
        assert bare["data_points"] == [], bare
        assert "TRUNCATED" in bare["insight"], bare
        assert "no prior knowledge" not in bare["insight"], bare
        assert "tortoise_manage_sources" not in bare["insight"], bare

        named = sdk._issue_insight(title=self.QUERY, repo=self.REPO, limit=1)
        assert named["no_prior_knowledge"] is False, named
        assert named["repo_not_indexed"] is False, named
        assert named["has_prior"] is False, named
        assert named[TRUNCATED_FIELD] is True, named
        assert "TRUNCATED" in named["insight"], named
        assert "tortoise_manage_sources" not in named["insight"], named
        assert _jsonl_events(ledger, "read") == [], (
            "a truncated empty read must credit no delivered Point")
        assert _jsonl_events(ledger, "query") == [], (
            "a truncated empty read must add no ledger event — it exits "
            "before the served-hit accounting")

        # (b) A COMPLETE read that saw zero Objects keeps the existing answer.
        self._install_candidates(monkeypatch, sdk, [],
                                 incomplete=False, exact=True)
        complete = sdk._issue_insight(title=self.QUERY, repo=self.REPO, limit=1)
        assert complete["no_prior_knowledge"] is True, complete
        assert complete[TRUNCATED_FIELD] is False, complete
        assert "no prior knowledge" in complete["insight"], complete

        # (c) One unrelated Object + a named repository keeps the existing
        # repo_not_indexed reply, even on a truncated read.
        sdk.create_entity("object", name="unrelated local object")
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Object) RETURN count(o)").result_set[0][0] == 1
        self._install_candidates(monkeypatch, sdk, [],
                                 incomplete=True, exact=False)
        unrelated = sdk._issue_insight(title=self.QUERY, repo=self.REPO, limit=1)
        assert unrelated["repo_not_indexed"] is True, unrelated
        assert unrelated["no_prior_knowledge"] is False, unrelated
        assert "no indexed issues" in unrelated["insight"], unrelated
        assert unrelated[TRUNCATED_FIELD] is True, unrelated

    def test_record_only_hit_scope_current_excludes_retracted_and_credits_once(
            self, sdk, tmp_path, monkeypatch, force_sparse_tfidf):
        import json

        from tortoise.mcp_auth import _current_org_id

        ledger, usage = self._isolate_read_streams(monkeypatch, tmp_path)

        # History-shaped query: without the explicit current scope the ended
        # route returns the retracted point, which also clears relevance.
        q = "has anything we relied on been withdrawn"
        live = sdk._create_point(
            kind="decision",
            content="decision: has anything we relied on been withdrawn live refresh",
            dedup=False)
        retracted = sdk._create_point(
            kind="decision",
            content="decision: has anything we relied on been withdrawn retracted refresh",
            dedup=False)
        sdk._retract_point(retracted["id"])
        # The live point is record-only: its graph copy leaves memory.
        assert sdk.delete_knowledge(live["id"]) is True
        remaining = sdk._get_proj().g.ro_query(
            "MATCH (p:Point) RETURN p.id, p.status, p.content").result_set
        assert [list(row) for row in remaining] == [
            [retracted["id"], "retracted", retracted["content"]]], (
            f"precondition: only the retracted graph copy remains, got {remaining!r}")

        real_fts = sdk._tortoise_fts_query
        live_hit = self._hit(live["id"], live["content"])

        def _candidate_boundary(*args, **kwargs):
            real_hits = real_fts(*args, **kwargs)
            # Appended AFTER the real candidates so a leaked retracted point
            # would take the top slot (payload, preview and credit).
            return [*real_hits, dict(live_hit)]

        monkeypatch.setattr(sdk, "_tortoise_fts_query", _candidate_boundary)

        import tortoise.mcp_server as ms
        target = {"sdk": sdk}
        monkeypatch.setattr(ms, "_get_org_sdk", lambda: target["sdk"])

        org_a = "org-16155-r3a"
        org_token = _current_org_id.set(org_a)
        try:
            before_reads = _jsonl_events(ledger, "read")
            before_serves = _jsonl_events(usage, "serve")
            mcp_reply = ms.tortoise_search_knowledge(
                query=q, mode="issue_insight", scope="current", limit=1)

            assert [dp["content"] for dp in mcp_reply["data_points"]] == [
                live["content"][:200]]
            assert mcp_reply["more_in_graph"] == live["content"][:80]
            assert retracted["id"] not in json.dumps(mcp_reply)
            assert "retracted" not in json.dumps(mcp_reply)
            reads = _jsonl_events(ledger, "read")[len(before_reads):]
            serves = _jsonl_events(usage, "serve")[len(before_serves):]
            assert [(e["key"], e["tenant"]) for e in reads] == [
                (live["id"], org_a)]
            assert [(e["key"], e["tenant"]) for e in serves] == [
                (live["id"], org_a)]

            # SDK path with explicit current scope returns the same selection.
            before_sdk_reads = _jsonl_events(ledger, "read")
            sdk_reply = sdk.search_knowledge(
                q, mode="issue_insight", scope="current", limit=1)
            assert [dp["content"] for dp in sdk_reply["data_points"]] == [
                live["content"][:200]]
            assert retracted["id"] not in json.dumps(sdk_reply)
            assert len(_jsonl_events(ledger, "read")) == len(before_sdk_reads) + 1

            # Another isolated Organization cannot see this Organization's hit.
            org_b = "org-16155-r3b"
            org_b_dir = tmp_path / "org_b"
            org_b_dir.mkdir()
            sdk_b = _sdk(org_b_dir)
            target["sdk"] = sdk_b
            _current_org_id.set(org_b)
            before_b_reads = _jsonl_events(ledger, "read")
            other = ms.tortoise_search_knowledge(
                query=q, mode="issue_insight", scope="current", limit=1)
            assert other["data_points"] == []
            assert live["id"] not in json.dumps(other)
            assert retracted["id"] not in json.dumps(other)
            new_b_reads = _jsonl_events(ledger, "read")[len(before_b_reads):]
            assert all(e["key"] not in (live["id"], retracted["id"])
                       for e in new_b_reads)

            # A complete no-match control on the first Organization.
            target["sdk"] = sdk
            _current_org_id.set(org_a)
            before_nomatch_reads = _jsonl_events(ledger, "read")
            no_match = ms.tortoise_search_knowledge(
                query="xylophone quokka", mode="issue_insight",
                scope="current", limit=1)
            assert no_match["data_points"] == []
            assert live["id"] not in json.dumps(no_match)
            assert retracted["id"] not in json.dumps(no_match)
            assert len(_jsonl_events(ledger, "read")) == len(
                before_nomatch_reads), (
                "a complete no-match read must credit no delivered Point")
        finally:
            _current_org_id.reset(org_token)
