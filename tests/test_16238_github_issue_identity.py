"""GitHub issue identity across imports, transports and record-only restores."""
from __future__ import annotations

import os
from contextlib import closing
from types import SimpleNamespace

import pytest

from tests._github_mock import gh_issue
from tests.test_9078_record_written_by_production_path import (
    RECORD_DB_ENV,
    _app_role_dsn,
    _ensure_record_schema,
    _new_tenant,
    _seed_tenant,
)
from tests.test_16154_empty_issue_lookup import _import_issues
from tests.test_16310_record_repeat_preserves_created_at import _restore_graph
from tortoise import github_map, record_writer
from tortoise.connectors.github import GitHubConnector
from tortoise.ep_visibility import ep_visibility_scope
from tortoise.sdk import TortoiseSDK

REPO = "Mixed-Org/Islands"
OID = f"github-issue-{REPO}-103"


def _issue(state="open", day=19, repo=REPO, upstream=12344):
    ts = f"2026-07-{day}T12:00:00Z"
    return dict(gh_issue(103, repo=repo, state=state, updated_at=ts,
                         closed_at=ts if state == "closed" else None),
                id=upstream, node_id=f"I_{upstream}",
                repository_url=f"https://api.github.com/repos/{repo}")


@pytest.fixture
def sdk(tmp_path, monkeypatch):
    monkeypatch.setattr("tortoise.embeddings.compute_embedding", lambda *a, **kw: None)
    live = tmp_path / "live"
    live.mkdir()
    client = TortoiseSDK(str(live / "test.db"), event_log_path=str(live / "events.jsonl"))
    try:
        yield client
    finally:
        client.close()


def _check(sdk, proj, closed, suffixes):
    rows = proj.g.ro_query(
        "MATCH (o:Object) WHERE o.objectKind='pm:issue' "
        "RETURN o.id, o.url, o.isClosed").result_set
    assert rows == [[OID, _issue()["html_url"], closed]]
    assert proj.g.ro_query(
        "MATCH (o:Object) RETURN o.externalId, o.githubIssueId, o.githubNodeId"
    ).result_set == [[f"github:issue:{REPO}#103", "12344", "I_12344"]]
    events = proj.g.ro_query(
        "MATCH (e:Event) WHERE e.eventKind STARTS WITH 'github.issue.' "
        "RETURN e.eventId").result_set
    assert sorted(r[0] for r in events) == sorted(f"{OID}-{s}" for s in suffixes)
    for key in (REPO, REPO.lower(), REPO.upper()):
        assert sdk._issue_insight_repo_issues(proj, key) == {
            "repo": key, "prior_issues": 1, "open": int(not closed)}


def _walk(sdk, variant, restore=None):
    history = []
    for repo, state, day, suffix in [
        (REPO.upper() if restore else REPO, "open", 19, "created"),
        (variant, "closed", 20, "closed"),
        (REPO.upper(), "closed", 20, None),
        (REPO.lower(), "open", 21, "reopened"),
    ]:
        stats = _import_issues(sdk, repo, [_issue(state, day)])
        assert not stats["errors"] and stats["events_minted"] == int(bool(suffix)), stats
        if suffix:
            history.append(suffix)
        closed = state == "closed"
        assert sdk.get_entity(OID, cache_only=True)["isClosed"] is closed
        _check(sdk, sdk._get_proj(), closed, history)
        if restore:
            with closing(restore()) as restored:
                _check(sdk, restored, closed, history)


@pytest.mark.parametrize("variant", ["mixed-org/Islands", "Mixed-Org/islands", REPO.lower()])
def test_case_changes_keep_one_history(sdk, variant):
    _walk(sdk, variant)
    other = "mixed-org/islands-2"
    _import_issues(sdk, other, [_issue("closed", 20, other, 999)])
    assert sdk.get_entity(f"github-issue-{other}-103")["isClosed"]
    assert not sdk.get_entity(OID)["isClosed"]


def test_record_restore_keeps_one_issue(tmp_path, monkeypatch, sdk):
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} required for Postgres restore")
    psycopg2 = pytest.importorskip("psycopg2")
    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        tenant = _new_tenant()
        _seed_tenant(admin, tenant)
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
        targets = iter(range(4))

        def restore():
            with admin.cursor() as cur:
                cur.execute("SELECT node_key FROM public.object WHERE org_id=%s AND graph_id=%s",
                            tenant)
                assert cur.fetchall() == [(OID,)]
            target = tmp_path / f"empty-{next(targets)}"
            target.mkdir()
            return _restore_graph(dsn, tenant, target, target.name)

        try:
            with record_writer.use_record_tenant(*tenant):
                _walk(sdk, REPO.lower(), restore)
        finally:
            record_writer._release_pooled_connections()


def test_previous_anchor_survives_connector_and_indexer(sdk, monkeypatch, tmp_path):
    from tortoise.connectors.event_feed import admit_connector_events

    proj = sdk._get_proj()
    # Before #16238 the operator spelling could differ from GitHub's URL.
    manual_id = sdk.create_entity("object", f"{REPO}#103", objectKind="pm:issue")["node"]["id"]
    old = gh_issue(103, repo=REPO.lower())
    sdk._apply_and_journal(proj, github_map.issue_to_object(old, REPO, bound_repo=REPO))
    sdk._apply_and_journal(proj, github_map.issue_to_event(old, REPO, bound_repo=REPO))
    connector = GitHubConnector({"repo": REPO.upper()})
    closed = _issue("closed", 20, REPO.lower())
    nudge = connector.parse_webhook(
        event_type="issues", payload={"repository": {"full_name": REPO},
                                      "action": "closed", "issue": closed})
    assert not nudge.ignored
    monkeypatch.setattr(connector, "_gh_api_json",
                        lambda path, **kw: [closed] if "/issues?" in path else [])
    batch = connector.poll_events(connector={}, cursor={}, credential=None)
    scope = {"logicalSourceKey": "github:first", "connectorId": "first"}
    ledger = []
    report = admit_connector_events(sdk, batch.events, admission_scope=scope,
                                    ledger_record=lambda coord, rid: ledger.append((coord, rid)))
    assert report.created_event_ids == (f"{OID}-closed",)
    assert (f"issue:{REPO}#103", f"{OID}-closed") in ledger
    log = tmp_path / "live" / "events.jsonl"
    before = log.read_bytes()
    connector.repo = REPO.lower()
    retry = connector.poll_events(connector={}, cursor={}, credential=None)
    assert admit_connector_events(sdk, retry.events, admission_scope=scope).created == 0
    assert log.read_bytes() == before
    with pytest.raises(PermissionError):
        admit_connector_events(sdk, batch.events, admission_scope={"connectorId": "another"})
    assert sdk.get_entity(OID)["isClosed"]
    assert not sdk.get_entity(manual_id).get("isClosed")
    stats = _import_issues(sdk, REPO.lower(), [_issue("open", 21)])
    assert not stats["errors"] and stats["events_minted"] == 1
    assert not sdk.get_entity(OID)["isClosed"]
    assert proj.g.ro_query("MATCH (o:Object) WHERE o.id <> $manual RETURN o.id, o.url",
                           params={"manual": manual_id}).result_set == [
        [OID, old["html_url"]]]
    assert proj.g.ro_query("MATCH (e:Event) WHERE e.eventKind STARTS WITH 'github.issue.' "
                           "RETURN count(e)").result_set == [[3]]


@pytest.mark.parametrize("during_write", [False, True])
def test_case_variant_cannot_revive_erased_issue(sdk, monkeypatch, during_write):
    from tests.test_connector_event_feed import CONN, ORG, T0, _cp, _FakeGitHub, _worker

    cp = _cp(config={"repo": REPO.upper()})
    tombstones = [{
        "id": "tomb", "org_id": ORG, "connector_id": CONN,
        "logical_source_key": f"github:{CONN}",
        "external_coordinate": f"issue:{REPO.swapcase()}#103",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    }]
    if during_write:
        _import_issues(sdk, REPO, [_issue()])
        original = sdk._apply_and_journal

        def erase_after_write(*args, **kwargs):
            result = original(*args, **kwargs)
            cp.tables["connector_erasure_tombstones"] = tombstones
            return result

        monkeypatch.setattr(sdk, "_apply_and_journal", erase_after_write)
    else:
        cp.tables["connector_erasure_tombstones"] = tombstones
    worker = _worker(cp, sdk, _FakeGitHub(
        repo=REPO.upper(), issues=[_issue("closed", 20, REPO.lower())]))
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    result = worker.run_one(T0)
    assert (result.events_withheld, result.events_admitted, result.events_created) == (1, 0, 0)
    assert not sdk._get_proj().g.ro_query("MATCH (o:Object) RETURN o.id").result_set
    assert not sdk._get_proj().g.ro_query(
        "MATCH (e:Event {eventKind:'github.issue.closed'}) RETURN e.eventId").result_set


def test_self_hosted_ingest_and_webhook_share_legacy_anchor(tmp_path, monkeypatch):
    from tortoise.projection import FalkorProjection

    monkeypatch.setattr("tortoise.embeddings.compute_embedding", lambda *a, **kw: None)
    with closing(FalkorProjection(str(tmp_path / "connector.db"))) as proj:
        old = gh_issue(103, repo=REPO.lower())
        proj.apply(github_map.issue_to_object(old, REPO, bound_repo=REPO))
        proj.apply(github_map.issue_to_event(old, REPO, bound_repo=REPO))
        connector = GitHubConnector({"repo": REPO.upper()},
                                    api=SimpleNamespace(get_proj=lambda: proj))
        monkeypatch.setattr(connector, "poll_raw_issues", lambda: [old])
        monkeypatch.setattr(connector, "poll", lambda: [connector._issue_to_event(old)])
        connector.ingest(proj)
        assert proj.g.ro_query("MATCH (o:Object) RETURN o.id").result_set == [[OID]]
        for action, state, day in [("closed", "closed", 20), ("closed", "closed", 20),
                                   ("reopened", "open", 21)]:
            event = connector._webhook_to_event(
                "issues", {"action": action, "issue": _issue(state, day, REPO.lower())})
            connector._fold_webhook_event(event)
            assert proj.g.ro_query("MATCH (o:Object) RETURN o.id, o.isClosed").result_set == [
                [OID, state == "closed"]]
        assert proj.g.ro_query("MATCH (e:Event) RETURN e.eventId ORDER BY e.eventId").result_set == [
            [f"{OID}-{suffix}"] for suffix in ("closed", "created", "reopened")]


def test_legacy_transports_refuse_conflicting_coordinates(sdk):
    _import_issues(sdk, REPO, [_issue()])
    connector = GitHubConnector({"repo": REPO.lower()},
                                api=SimpleNamespace(get_proj=sdk._get_proj))
    conflict = _issue("closed", 20, upstream=999)
    event = connector._webhook_to_event("issues", {"action": "closed", "issue": conflict})
    with pytest.raises(ValueError):
        connector._fold_webhook_event(event)
    assert not sdk.get_entity(OID)["isClosed"]
    with pytest.raises(ValueError):
        connector._issue_to_entities({"number": 103, "title": "Moved",
                                      "url": "https://github.com/other/Islands/issues/103"})
    with pytest.raises(ValueError):
        connector._issue_to_entities(dict(
            _issue(), repository_url="https://api.github.com/repos/other/Islands"))
    # A previously imported record can itself carry a conflicting URL.
    other = "other/Islands"
    old = github_map.issue_to_object(_issue(), other, bound_repo=other)
    sdk._apply_and_journal(sdk._get_proj(), old)
    assert _import_issues(sdk, other, [_issue(repo=other)])["errors"]


def test_hidden_rows_conflicts_and_retained_imports(sdk):
    from tests.test_16155_issue_insight_repo_objects import _legacy_observation

    proj = sdk._get_proj()
    _import_issues(sdk, REPO, [_issue()])
    retained = _legacy_observation(sdk, REPO.upper(), 104)
    assert sdk._issue_insight_repo_issues(proj, REPO.lower())["prior_issues"] == 2
    with ep_visibility_scope({retained}):
        assert sdk._issue_insight_repo_issues(proj, REPO.lower())["prior_issues"] == 1
        with pytest.raises(PermissionError):
            _import_issues(sdk, REPO.lower(), [_issue("closed", 20)])
    with ep_visibility_scope(set()):
        assert sdk._issue_insight_repo_issues(proj, REPO)["prior_issues"] == 0
    stats = _import_issues(sdk, REPO.lower(), [_issue("closed", 20, upstream=999)])
    assert stats["errors"] and not sdk.get_entity(OID)["isClosed"]
    moved = _issue("closed", 20, repo="other/Islands")
    assert _import_issues(sdk, REPO.lower(), [moved])["errors"]
    assert not sdk.get_entity(OID)["isClosed"]
    # Two old keys cannot be disambiguated by the caller's spelling.
    second = github_map.issue_to_object(_issue(), REPO, bound_repo=REPO.lower())
    sdk._apply_and_journal(proj, second)
    with pytest.raises(RuntimeError):
        sdk._issue_insight_repo_issues(proj, REPO)
    with ep_visibility_scope({OID, second["id"]}), pytest.raises(RuntimeError):
        sdk._issue_insight_repo_issues(proj, REPO.lower())
    with pytest.raises(ValueError):
        _import_issues(sdk, REPO.upper(), [_issue("closed", 20)])
    with ep_visibility_scope({OID}):
        assert sdk._issue_insight_repo_issues(proj, REPO.lower())["open"] == 1


def test_issue_urls_remain_owner_and_graph_scoped(sdk, tmp_path):
    from tortoise.session_link import _resolve_targets, extract_refs

    _import_issues(sdk, REPO, [_issue()])
    proj = sdk._get_proj()
    assert _resolve_targets(proj, extract_refs(_issue()["html_url"].lower())) == [OID]
    assert not _resolve_targets(proj, extract_refs("https://github.com/other/Islands/issues/103"))
    with ep_visibility_scope(set()):
        assert not _resolve_targets(proj, extract_refs(_issue()["html_url"]))
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    with closing(TortoiseSDK(str(sibling / "sibling.db"), graph_name="test_16238_sibling",
                             event_log_path=str(sibling / "events.jsonl"))) as other:
        _import_issues(other, REPO.upper(), [_issue("closed", 20)])
        assert other.get_entity(OID)["isClosed"]
        assert not sdk.get_entity(OID)["isClosed"]
