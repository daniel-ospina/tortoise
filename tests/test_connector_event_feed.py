"""#7881 — live connector event feed (GitHub first) on the #2639 worker.

Covers the #7881 indicators end-to-end against the real embedded SDK:

1. provider-agnostic event seam (``ConnectorEvent`` / ``ConnectorEventAdapter``
   / ``EventFeedIngress``) registered on the durable #2639 worker — Linear and
   Slack-shaped adapters plug in with zero shared-path changes;
2. idempotent webhook + poll replay of PR merge / issue close / check-run
   completion events (duplicate delivery key, same-node replay, zero new
   nodes);
3. deduplication against nodes already ingested by the GitHub indexer/producer
   (same Object/Event/Source identity);
4. automatic worldview status update (issue close advances the Object's
   position to terminal; PR merge updates the PR event kind);
5. cursor recovery when a webhook is missed (scheduled poll heals the gap).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
try:
    from cryptography.fernet import Fernet as _Fernet
    os.environ.setdefault("TORTOISE_ENCRYPTION_KEY", _Fernet.generate_key().decode())
except Exception:  # pragma: no cover
    pass

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._embedded import _wipe_or  # noqa: E402
from tests.fake_control_plane import FakeControlPlane  # noqa: E402
from tortoise import github_map  # noqa: E402
from tortoise.connectors.event_feed import (  # noqa: E402
    ConnectorEvent,
    ConnectorEventBatch,
    EventFeedIngress,
    WebhookNudge,
    build_connector_event_worker,
)
from tortoise.connectors.github import GitHubConnector  # noqa: E402
from tortoise.connectors.sync_worker import ConnectorSyncWorker  # noqa: E402

T0 = datetime(2026, 1, 5, 12, 0, 0, tzinfo=UTC)
ORG = "org-event-feed"
CONN = "11111111-0000-0000-0000-0000000000e1"
REPO = "acme/repo1"


@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    monkeypatch.setattr(
        "tortoise.embeddings.compute_embedding", lambda *a, **k: None)


@pytest.fixture(scope="module")
def sdk(tmp_path_factory):
    from tortoise.sdk import TortoiseSDK

    store = TortoiseSDK(str(tmp_path_factory.mktemp("event_feed") / "ev.db"))
    yield store
    store.close()


@pytest.fixture(autouse=True)
def _clean_graph(sdk):
    _wipe_or(sdk._get_proj())


def _cp(*, source_type: str = "github", connector_id: str = CONN,
        config: dict | None = None) -> FakeControlPlane:
    return FakeControlPlane(tables={
        "organizations": [
            {"id": ORG, "name": "Org", "graph_name": "org_event_feed"},
        ],
        "connectors": [
            {"id": connector_id, "org_id": ORG, "source_type": source_type,
             "config": config if config is not None else {"repo": REPO},
             "sync_status": "idle", "sync_cursor": None,
             "credential_enc": None, "config_generation": 1,
             "graph_id": "graph-event-feed", "created_at": T0.isoformat()},
        ],
        "connector_sync_jobs": [],
    })


def _worker(cp, sdk, adapter) -> ConnectorSyncWorker:
    return ConnectorSyncWorker(
        cp, sdk_factory=lambda **_: sdk, worker_id="w-event",
        adapters={getattr(adapter, "provider", "github"): adapter},
        clock=lambda: T0,
    )


def _issue(number: int, *, state: str = "open",
           updated_at: str = "2026-07-19T12:00:00Z",
           closed_at: str | None = None) -> dict:
    return {
        "number": number,
        "title": f"Issue {number}",
        "state": state,
        "created_at": "2026-07-10T10:00:00Z",
        "updated_at": updated_at,
        "closed_at": closed_at,
        "html_url": f"https://github.com/{REPO}/issues/{number}",
        "body": "body",
        "labels": [],
        "assignees": [],
        "user": {"login": "alice"},
    }


def _pr(number: int, *, state: str = "open",
        updated_at: str = "2026-07-19T12:00:00Z",
        merged_at: str | None = None) -> dict:
    pr = _issue(number, state=state, updated_at=updated_at)
    pr["title"] = f"PR {number}"
    pr["html_url"] = f"https://github.com/{REPO}/pull/{number}"
    pr["merged_at"] = merged_at
    pr["pull_request"] = {
        "url": f"https://api.github.com/repos/{REPO}/pulls/{number}",
        "merged_at": merged_at,
    }
    return pr


class _FakeGitHub(GitHubConnector):
    """GitHubConnector with the ``gh api`` transport replaced by fixtures."""

    def __init__(self, *, repo: str = REPO, issues: list[dict] | None = None,
                 head_shas: dict[int, str] | None = None,
                 check_runs: dict[str, list[dict]] | None = None):
        super().__init__(config={
            "repo": repo, "webhook_secret": "test-secret",
            "clock": lambda: datetime(2026, 7, 20, 8, 0, 0, tzinfo=UTC),
        })
        self.issues = list(issues or [])
        self.head_shas = dict(head_shas or {})
        self.check_runs = {k: list(v) for k, v in (check_runs or {}).items()}
        self.api_calls: list[str] = []

    def _gh_api_json(self, path, *, paginate=False, credential=None):
        self.api_calls.append(path)
        if "/issues" in path:
            return list(self.issues)
        if "/pulls" in path:
            return [
                {"number": n, "head": {"sha": sha}}
                for n, sha in self.head_shas.items()
            ]
        if "/check-runs" in path:
            sha = path.split("/commits/", 1)[1].split("/", 1)[0]
            return {"total_count": len(self.check_runs.get(sha, [])),
                    "check_runs": list(self.check_runs.get(sha, []))}
        return []


def _sign(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _deliver_webhook(worker, *, event_type: str, payload: dict,
                     delivery: str, secret: str = "test-secret",
                     signing_secret: str | None = None,
                     connector_id: str = CONN) -> dict:
    import json

    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {
        "X-GitHub-Event": event_type,
        "X-GitHub-Delivery": delivery,
        "X-Hub-Signature-256": _sign(signing_secret or secret, body),
    }
    return EventFeedIngress(worker).handle_webhook(
        org_id=ORG,
        connector_id=connector_id,
        source_type="github",
        event_type=event_type,
        payload=payload,
        headers=headers,
        body=body,
        secret=secret,
    )


def _node_counts(proj) -> dict[str, int]:
    return {
        label: proj.g.query(
            f"MATCH (n:{label}) RETURN count(n)").result_set[0][0]
        for label in ("Object", "Event", "Subject", "Point", "Source")
    }


def _object_position(proj, object_id: str):
    rows = proj.g.query(
        "MATCH (o:Object {id:$id}) RETURN o.pipelineStageId, o.pipelineSlot, "
        "o.isClosed, o.status",
        params={"id": object_id},
    ).result_set
    return tuple(rows[0]) if rows else None


def _connector_row(cp, connector_id: str = CONN) -> dict:
    return next(c for c in cp.tables["connectors"] if c["id"] == connector_id)


# ── (a) idempotent webhook/poll replay + worldview status ───────────────────


def test_issue_close_webhook_poll_replay_and_status_fold(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)

    # First poll: issue created event + Object.
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    first = worker.run_one(T0)
    assert first is not None and first.status == "done"
    assert first.events_created == 1
    cursor_open = dict(_connector_row(cp)["sync_cursor"])
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-created'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.issue.open"

    # Issue closes; delivery arrives via the authenticated webhook ingress.
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    payload = {
        "action": "closed",
        "repository": {"full_name": REPO},
        "issue": {"number": 1},
    }
    accepted = _deliver_webhook(worker, event_type="issues", payload=payload,
                                delivery="delivery-close-1")
    assert accepted["accepted"] is True and accepted["enqueued"] is True
    dup = _deliver_webhook(worker, event_type="issues", payload=payload,
                           delivery="delivery-close-1")
    assert dup["duplicate"] is True and dup["enqueued"] is False

    closed = worker.run_one(T0)
    assert closed is not None and closed.status == "done"
    assert closed.events_created == 1
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-closed'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.issue.closed"
    # Worldview updated automatically: terminal stage + durable close latch.
    stage, slot, is_closed, lifecycle = _object_position(
        proj, "github-issue-acme/repo1-1")
    assert (stage, slot, is_closed) == ("done", "terminal", True)
    assert lifecycle is None
    counts_after_close = _node_counts(proj)

    # Duplicate delivery is absorbed by the queue idempotency key — no job.
    assert worker.run_one(T0) is None
    assert _node_counts(proj) == counts_after_close

    # Poll replay from the OLD committed cursor re-emits the same close; the
    # deterministic eventId deduplicates and creates ZERO new nodes.
    _connector_row(cp)["sync_cursor"] = cursor_open
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    assert replay.events_deduped >= 1
    assert _node_counts(proj) == counts_after_close


def test_pr_merge_webhook_poll_replay_is_idempotent(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _pr(7, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    first = worker.run_one(T0)
    assert first is not None and first.status == "done"
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-pr-acme/repo1-7'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.pr.open"
    counts_open = _node_counts(proj)

    adapter.issues = [_pr(
        7, state="closed", updated_at="2026-07-20T09:00:00Z",
        merged_at="2026-07-20T09:00:00Z")]
    payload = {
        "action": "closed",
        "repository": {"full_name": REPO},
        "pull_request": {"number": 7, "merged": True},
    }
    accepted = _deliver_webhook(
        worker, event_type="pull_request", payload=payload,
        delivery="delivery-merge-1")
    assert accepted["enqueued"] is True
    # Duplicate same-delivery webhook does not enqueue a second job.
    assert _deliver_webhook(
        worker, event_type="pull_request", payload=payload,
        delivery="delivery-merge-1")["duplicate"] is True

    merged = worker.run_one(T0)
    assert merged is not None and merged.status == "done"
    # The PR uses one deterministic eventId: merge updates it in place.
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-pr-acme/repo1-7'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.pr.merged"
    assert _node_counts(proj) == counts_open
    assert merged.events_created == 0
    assert merged.events_deduped == 1

    # Poll replay from a pre-open cursor with the STALE open snapshot: still
    # one PR node, zero new nodes, and the merged Event must not regress.
    _connector_row(cp)["sync_cursor"] = {}
    adapter.issues = [_pr(
        7, state="open", updated_at="2026-07-19T12:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    assert _node_counts(proj) == counts_open
    merged_state = proj.g.query(
        "MATCH (e:Event {eventId:'github-pr-acme/repo1-7'}) "
        "RETURN e.eventKind, e.observedAt").result_set[0]
    assert merged_state[0] == "github.pr.merged"
    assert merged_state[1] == "2026-07-20T09:00:00Z"
    # Same-second stale open snapshot: merged is terminal regardless of tie.
    _connector_row(cp)["sync_cursor"] = {}
    adapter.issues = [_pr(
        7, state="open", updated_at="2026-07-20T09:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    tied = worker.run_one(T0)
    assert tied is not None and tied.status == "done"
    assert tied.events_created == 0
    merged_state = proj.g.query(
        "MATCH (e:Event {eventId:'github-pr-acme/repo1-7'}) "
        "RETURN e.eventKind, e.observedAt").result_set[0]
    assert merged_state[0] == "github.pr.merged"
    assert merged_state[1] == "2026-07-20T09:00:00Z"


def test_stale_open_snapshot_does_not_regress_closed_pr(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _pr(7, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_pr(
        7, state="closed", updated_at="2026-07-20T09:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-pr-acme/repo1-7'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.pr.closed"
    # Stale older open snapshot must not regress a closed-not-merged PR.
    _connector_row(cp)["sync_cursor"] = {}
    adapter.issues = [_pr(
        7, state="open", updated_at="2026-07-19T12:30:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    state = proj.g.query(
        "MATCH (e:Event {eventId:'github-pr-acme/repo1-7'}) "
        "RETURN e.eventKind, e.observedAt").result_set[0]
    assert state[0] == "github.pr.closed"
    assert state[1] == "2026-07-20T09:00:00Z"


def test_replay_closed_transition_without_created_node_does_not_mint_stub(
    sdk,
) -> None:
    cp = _cp()
    proj = sdk._get_proj()
    issue_closed = _issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")
    obj = github_map.issue_to_object(issue_closed, REPO, include_canonical=True)
    closed = github_map.issue_to_event(
        issue_closed, REPO, previous_state="open")
    assert obj and closed
    sdk._apply_and_journal(proj, obj)
    sdk._apply_and_journal(proj, closed)
    cursor = {
        "repo": REPO,
        "states": {"issue:1": "open"},
        "issues_updated_at": "2026-07-19T12:00:00Z",
        "issues_number": 1,
    }
    adapter = _FakeGitHub(issues=[issue_closed])
    worker = _worker(cp, sdk, adapter)
    _connector_row(cp)["sync_cursor"] = cursor
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_created == 0
    assert outcome.events_deduped == 1
    # No phantom contentless -created stub was minted.
    rows = proj.g.query(
        "MATCH (e:Event) WHERE e.eventId STARTS WITH "
        "'github-issue-acme/repo1-1' RETURN e.eventId ORDER BY e.eventId"
    ).result_set
    assert rows == [["github-issue-acme/repo1-1-closed"]]


def test_stale_replay_with_absent_resolved_event_reports_no_creation(
    sdk,
) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="closed", closed_at="2026-07-20T08:00:00Z",
               updated_at="2026-07-20T08:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    cursor = dict(_connector_row(cp)["sync_cursor"])
    # Keep the closed state machine but drop the timestamp so the stale open
    # item is re-emitted as -reopened, whose resolved Event node is absent.
    cursor.pop("issues_updated_at", None)
    cursor.pop("issues_number", None)
    _connector_row(cp)["sync_cursor"] = cursor
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-19T12:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    assert replay.events_deduped >= 1
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event) WHERE e.eventId STARTS WITH "
        "'github-issue-acme/repo1-1-reopened' RETURN count(e)"
    ).result_set[0][0] == 0


def test_check_run_completion_replay_is_idempotent(sdk) -> None:
    cp = _cp()
    historical = {
        "id": 9000, "name": "old-ci", "status": "completed",
        "conclusion": "success", "started_at": "2026-07-20T07:00:00Z",
        "completed_at": "2026-07-20T07:05:00Z",
        "html_url": "https://github.com/acme/repo1/runs/9000",
        "head_sha": "abc123",
    }
    check_run = {
        "id": 9001, "name": "python-ci", "status": "completed",
        "conclusion": "success", "started_at": "2026-07-20T08:00:00Z",
        "completed_at": "2026-07-20T08:05:00Z",
        "html_url": "https://github.com/acme/repo1/runs/9001",
        "head_sha": "abc123",
    }
    adapter = _FakeGitHub(
        issues=[_pr(7, state="open", updated_at="2026-07-20T08:00:00Z")],
        head_shas={7: "abc123"},
        check_runs={"abc123": [historical]},
    )
    worker = _worker(cp, sdk, adapter)
    # First poll establishes the check-run completion baseline and must NOT
    # dump the repo's historical CI runs as events.
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    baseline = worker.run_one(T0)
    assert baseline is not None and baseline.status == "done"
    baseline_cursor = dict(_connector_row(cp)["sync_cursor"])
    assert baseline_cursor["check_run_baseline_initialized"] is True
    assert baseline_cursor["check_run_baseline_at"]
    assert "abc123" not in baseline_cursor["check_run_pending_baseline_shas"]
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-check-run-acme/repo1-9000-success'}) "
        "RETURN count(e)").result_set[0][0] == 0

    # A later completion is emitted as a canonical graph event.
    adapter.check_runs["abc123"] = [historical, check_run]
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    first = worker.run_one(T0)
    assert first is not None and first.status == "done"
    assert first.events_created == 1
    cursor_after = dict(_connector_row(cp)["sync_cursor"])
    rows = proj.g.query(
        "MATCH (e:Event {eventId:'github-check-run-acme/repo1-9001-success'}) "
        "RETURN e.eventKind, e.conclusion").result_set
    assert [tuple(r) for r in rows] == [("github.check_run.completed", "success")]
    counts = _node_counts(proj)

    # Steady poll from the committed watermark re-emits nothing.
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    steady = worker.run_one(T0)
    assert steady is not None and steady.status == "done"
    assert steady.events_created == 0 and steady.events_deduped == 0

    # Replay from a cursor with the seen map cleared but the same completion
    # in range: deterministic eventId dedups, zero new nodes.
    replay_cursor = dict(cursor_after)
    replay_cursor["check_run_seen"] = {
        "abc123:9000:success": "success",
    }
    replay_cursor["check_run_baseline_initialized"] = True
    replay_cursor["check_run_baseline_at"] = "2026-07-20T08:00:00+00:00"
    replay_cursor["check_run_pending_baseline_shas"] = []
    _connector_row(cp)["sync_cursor"] = replay_cursor
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    assert replay.events_deduped >= 1
    assert _node_counts(proj) == counts

    payload = {
        "action": "completed",
        "repository": {"full_name": REPO},
        "check_run": {"id": 9001, "conclusion": "success"},
    }
    accepted = _deliver_webhook(
        worker, event_type="check_run", payload=payload,
        delivery="delivery-check-1")
    assert accepted["enqueued"] is True
    assert _deliver_webhook(
        worker, event_type="check_run", payload=payload,
        delivery="delivery-check-1")["duplicate"] is True
    webhook_outcome = worker.run_one(T0)
    assert webhook_outcome is not None and webhook_outcome.status == "done"
    assert webhook_outcome.events_created == 0
    assert webhook_outcome.events_deduped == 0
    # A non-completed check run maps to no event.
    assert github_map.check_run_to_event(
        {**check_run, "status": "in_progress", "conclusion": None},
        REPO) is None

def test_check_run_webhook_recovers_completion_without_pr_update(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(
        issues=[_pr(7, state="open", updated_at="2026-07-20T08:00:00Z")],
        head_shas={7: "zzz-target",
                   **{100 + i: f"othersha{i}" for i in range(25)}},
        check_runs={"zzz-target": []},
    )
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    cursor_first = dict(_connector_row(cp)["sync_cursor"])
    # One bounded pulls page (per_page=100) still keeps >20 head SHAs.
    assert len(cursor_first["check_run_shas"]) == 26
    assert "zzz-target" in cursor_first["check_run_shas"]
    check_run_calls = [p for p in adapter.api_calls if "/check-runs" in p]
    assert len(check_run_calls) <= 10  # bounded scan window

    # The check run completes WITHOUT the PR's updated_at moving (GitHub does
    # not bump the PR on a check-run completion). A webhook nudge must recover
    # it from the HEAD SHA, not from a changed PR item.
    adapter.check_runs["zzz-target"] = [{
        "id": 9002, "name": "lint", "status": "completed",
        "conclusion": "failure", "started_at": "2026-07-20T08:01:00Z",
        "completed_at": "2026-07-20T08:03:00Z",
        "html_url": "https://github.com/acme/repo1/runs/9002",
        "head_sha": "zzz-target",
    }]
    payload = {
        "action": "completed",
        "repository": {"full_name": REPO},
        "check_run": {"id": 9002, "conclusion": "failure"},
    }
    assert _deliver_webhook(
        worker, event_type="check_run", payload=payload,
        delivery="delivery-check-2")["enqueued"] is True
    healed = worker.run_one(T0)
    assert healed is not None and healed.status == "done"
    assert healed.events_created == 1
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-check-run-acme/repo1-9002-failure'}) "
        "RETURN e.conclusion").result_set[0][0] == "failure"


# ── (b) dedup against already-ingested graph nodes ──────────────────────────


def test_event_feed_dedupes_against_existing_indexer_nodes(sdk) -> None:
    proj = sdk._get_proj()
    issue_open = _issue(1, state="open", updated_at="2026-07-19T12:00:00Z")
    # Simulate the GitHub indexer/producer having already written the Object
    # and the creation Event with the shared github_map vocabulary.
    obj = github_map.issue_to_object(issue_open, REPO, include_canonical=True)
    ev = github_map.issue_to_event(issue_open, REPO)
    subjects, _ = github_map.issue_to_subjects(issue_open)
    assert obj is not None and ev is not None
    sdk._apply_and_journal(proj, obj)
    for subject in subjects:
        sdk._apply_and_journal(proj, subject)
    sdk._apply_and_journal(proj, ev)
    counts_before = _node_counts(proj)

    cp = _cp()
    adapter = _FakeGitHub(issues=[issue_open])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_created == 0
    assert outcome.events_deduped >= 1
    assert _node_counts(proj) == counts_before
    # The feed-deduped indexer nodes are now erasure-sweepable (incl. the
    # pre-existing Event and its Source).
    from tortoise.connectors.analytic_base import _sweep_coordinate_entities
    swept_ids = {nid for nid, _p in
                 _sweep_coordinate_entities(sdk, "issue:acme/repo1#1")}
    assert {
        "github-issue-acme/repo1-1",
        "github-issue-acme/repo1-1-created",
    } <= swept_ids
    assert "github-user:alice" not in swept_ids
    source_id = proj.g.query(
        "MATCH (s:Source) WHERE s.url = $url RETURN s.id",
        params={"url": f"https://github.com/{REPO}/issues/1"},
    ).result_set[0][0]
    assert str(source_id) in swept_ids

    # Now the close transition arrives: only the new `-closed` Event is added;
    # Object/Source/Subject are deduplicated by identity.
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    closed = worker.run_one(T0)
    assert closed is not None and closed.status == "done"
    assert closed.events_created == 1
    after = _node_counts(proj)
    assert after["Object"] == counts_before["Object"] == 1
    assert after["Event"] == counts_before["Event"] + 1
    assert after["Source"] == counts_before["Source"]


# ── (c) cursor recovery when a webhook is missed ────────────────────────────


def test_missed_webhook_is_recovered_by_cursor_poll(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    first = worker.run_one(T0)
    assert first is not None and first.status == "done"
    cursor_open = dict(_connector_row(cp)["sync_cursor"])
    assert cursor_open["issues_updated_at"] == "2026-07-19T12:00:00Z"

    # The close happens upstream and its webhook is DROPPED (never delivered).
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    # Scheduled reconciliation poll (no webhook) heals the gap from the cursor.
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    healed = worker.run_one(T0)
    assert healed is not None and healed.status == "done"
    assert healed.events_created == 1
    assert healed.cursor_advanced is True
    assert any("since=2026-07-19T12" in path for path in adapter.api_calls)
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-closed'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.issue.closed"
    stage, slot, is_closed, _ = _object_position(
        proj, "github-issue-acme/repo1-1")
    assert (stage, slot, is_closed) == ("done", "terminal", True)
    assert _connector_row(cp)["sync_cursor"]["issues_updated_at"] == (
        "2026-07-20T08:00:00Z")


# ── (d) connector-generic interface readiness ───────────────────────────────


class _GenericEventAdapter:
    """Minimal Linear/Slack-shaped adapter — only the protocol, no shared edits."""

    def __init__(self, provider: str, event: ConnectorEvent):
        self.provider = provider
        self.event = event
        self.calls: list[dict] = []

    def poll_events(self, *, connector, cursor, credential):
        self.calls.append({
            "connector_id": connector.get("id"),
            "cursor": dict(cursor) if cursor else None,
            "credential": credential,
        })
        return ConnectorEventBatch(
            events=(self.event,),
            next_cursor={"page": 1},
            metrics={"events": 1},
        )

    def verify_webhook(self, *, headers, body, secret=None, connector=None):
        return headers.get("X-Provider-Signature") == "valid"

    def parse_webhook(self, *, event_type, payload, headers=None, connector=None):
        return WebhookNudge(
            provider=self.provider,
            delivery_key=str(headers.get("X-Provider-Delivery") or ""),
            event_type=event_type,
            locator=str(payload.get("workspace") or ""),
        )


def _generic_event(provider: str, source_kind: str) -> ConnectorEvent:
    record = {
        "type": "EventRecorded",
        "eventId": f"{provider}-test-event-1",
        "eventKind": f"{provider}.task.completed",
        "subject": f"{provider}:issue:TEAM-1",
        "object": "Task 1",
        "startedAt": "2026-07-20T08:00:00Z",
        "endedAt": "2026-07-20T09:00:00Z",
        "source": f"{provider}:workspace",
        "sourceUrl": f"https://{provider}.example.test/issue/TEAM-1",
        "sourceKind": source_kind,
        "participants": [],
    }
    return ConnectorEvent(
        provider=provider,
        event_id=record["eventId"],
        event_kind=record["eventKind"],
        subject=record["subject"],
        occurred_at=record["endedAt"],
        delivery_key=f"{provider}:test-event-1",
        records=(record,),
        world_coordinate=f"{provider}:issue:TEAM-1",
    )


def test_linear_and_slack_adapters_use_the_same_seam(sdk) -> None:
    cp = FakeControlPlane(tables={
        "organizations": [
            {"id": ORG, "name": "Org", "graph_name": "org_event_feed"},
        ],
        "connectors": [
            {"id": "11111111-0000-0000-0000-0000000000aa", "org_id": ORG, "source_type": "linear",
             "config": {"workspace": "acme"}, "sync_status": "idle",
             "sync_cursor": None, "credential_enc": None,
             "config_generation": 1, "graph_id": "graph-event-feed",
             "created_at": T0.isoformat()},
            {"id": "11111111-0000-0000-0000-0000000000bb", "org_id": ORG, "source_type": "slack",
             "config": {"workspace": "acme"}, "sync_status": "idle",
             "sync_cursor": None, "credential_enc": None,
             "config_generation": 1, "graph_id": "graph-event-feed",
             "created_at": T0.isoformat()},
        ],
        "connector_sync_jobs": [],
    })
    linear = _GenericEventAdapter(
        "linear", _generic_event("linear", "linear_card"))
    slack = _GenericEventAdapter(
        "slack", _generic_event("slack", "slack_message"))
    worker = ConnectorSyncWorker(
        cp, sdk_factory=lambda **_: sdk, worker_id="w-generic",
        adapters={"linear": linear, "slack": slack}, clock=lambda: T0,
    )
    ingress = EventFeedIngress(worker)
    headers = {
        "X-Provider-Signature": "valid",
        "X-Provider-Delivery": "delivery-linear-1",
    }
    body = json.dumps({"workspace": "acme", "task": "TEAM-1"}).encode()
    result = ingress.handle_webhook(
        org_id=ORG, connector_id="11111111-0000-0000-0000-0000000000aa", source_type="linear",
        event_type="task.completed",
        payload={"workspace": "acme", "task": "TEAM-1"},
        headers=headers, body=body, secret="shared",
    )
    assert result["enqueued"] is True
    assert ingress.handle_webhook(
        org_id=ORG, connector_id="11111111-0000-0000-0000-0000000000aa", source_type="linear",
        event_type="task.completed",
        payload={"workspace": "acme", "task": "TEAM-1"},
        headers=headers, body=body, secret="shared",
    )["duplicate"] is True

    # Both provider adapters run through the same worker + admission door.
    outcomes = []
    for _ in range(2):
        outcome = worker.run_one(T0)
        if outcome is not None:
            outcomes.append(outcome)
    assert {o.connector_id for o in outcomes} == {"11111111-0000-0000-0000-0000000000aa"}
    assert outcomes[0].status == "done"
    assert outcomes[0].events_created == 1
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'linear-test-event-1'}) "
        "RETURN e.eventKind").result_set[0][0] == "linear.task.completed"

    # Slack-shaped adapter also runs with the identical shared path.
    assert worker.enqueue(ORG, "11111111-0000-0000-0000-0000000000bb", trigger="manual", now=T0)[
        "enqueued"]
    slack_outcome = worker.run_one(T0)
    assert slack_outcome is not None and slack_outcome.status == "done"
    assert slack_outcome.events_created == 1
    assert proj.g.query(
        "MATCH (e:Event {eventId:'slack-test-event-1'}) "
        "RETURN e.eventKind").result_set[0][0] == "slack.task.completed"
    # Replay of the Slack poll dedups to zero new nodes.
    counts = _node_counts(proj)
    _connector = next(
        c for c in cp.tables["connectors"] if c["id"] == "11111111-0000-0000-0000-0000000000bb")
    _connector["sync_cursor"] = None
    assert worker.enqueue(ORG, "11111111-0000-0000-0000-0000000000bb", trigger="manual", now=T0)[
        "enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    assert _node_counts(proj) == counts


def test_github_connector_exposes_event_adapter_interface(monkeypatch) -> None:
    gh = _FakeGitHub()
    assert gh.provider == "github"
    # Ping and unknown event types are acknowledged without a re-diff job.
    assert gh.parse_webhook(event_type="ping", payload={}) is None
    assert gh.parse_webhook(event_type="star", payload={}) is None
    # Foreign repo event is a verified but ignored nudge.
    nudge = gh.parse_webhook(
        event_type="issues",
        payload={"action": "closed",
                 "repository": {"full_name": "other/repo"},
                 "issue": {"number": 1}},
        headers={"X-GitHub-Delivery": "d1"},
    )
    assert nudge is not None and nudge.ignored is True
    assert nudge.reason == "repo_mismatch"
    # Signature verification fails closed when no secret exists at all, and
    # rejects tampering when a secret is configured.
    body = b'{"action":"closed"}'
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    no_secret = GitHubConnector(config={"repo": REPO})
    no_secret.webhook_secret = ""
    assert no_secret.verify_webhook(
        headers={"X-Hub-Signature-256": "sha256=" + "0" * 64},
        body=body, secret=None) is False
    sig = _sign("test-secret", body)
    assert gh.verify_webhook(
        headers={"X-Hub-Signature-256": sig}, body=body) is True
    assert gh.verify_webhook(
        headers={"X-Hub-Signature-256": sig}, body=body + b" ") is False


def test_ingress_rejects_bad_signature_and_ignores_foreign_repo(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[])
    worker = _worker(cp, sdk, adapter)
    bad = _deliver_webhook(
        worker, event_type="issues",
        payload={"action": "closed", "repository": {"full_name": REPO}},
        delivery="bad-sig", signing_secret="wrong-secret")
    assert bad["status_code"] == 403 and bad["enqueued"] is False
    assert cp.tables["connector_sync_jobs"] == []
    foreign = _deliver_webhook(
        worker, event_type="issues",
        payload={"action": "closed",
                 "repository": {"full_name": "other/repo"},
                 "issue": {"number": 1}},
        delivery="foreign-repo")
    assert foreign["accepted"] is True
    assert foreign["enqueued"] is False
    assert foreign["reason"] == "repo_mismatch"
    assert cp.tables["connector_sync_jobs"] == []
    # The signed body is the payload authority: a caller dict cannot smuggle a
    # different payload past the verified bytes.
    body = json.dumps({"action": "closed",
                       "repository": {"full_name": "other/repo"}}).encode()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "body-mismatch",
        "X-Hub-Signature-256": _sign("test-secret", body),
    }
    smuggled = EventFeedIngress(worker).handle_webhook(
        org_id=ORG, connector_id=CONN, source_type="github",
        event_type="issues",
        payload={"action": "closed", "repository": {"full_name": REPO},
                 "issue": {"number": 1}},
        headers=headers, body=body, secret="test-secret",
    )
    assert smuggled["reason"] == "repo_mismatch"
    assert smuggled["enqueued"] is False


def test_issue_close_reopen_close_mints_monotonic_transitions_and_repairs_state(
    sdk,
) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()

    # Close after the cursor LOST its states entry (the eviction case): the
    # frozen `-created` must stay open and a `-closed` transition must mint.
    lost_cursor = dict(_connector_row(cp)["sync_cursor"])
    lost_cursor["states"] = {}
    _connector_row(cp)["sync_cursor"] = lost_cursor
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    created_kind = proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-created'}) "
        "RETURN e.eventKind, e.endedAt").result_set[0]
    assert tuple(created_kind) == ("github.issue.open", None)
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-closed'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.issue.closed"

    # Reopen, then close again: distinct monotonic transition ids keep history.
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-22T08:00:00Z",
        updated_at="2026-07-22T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    rows = proj.g.query(
        "MATCH (e:Event) WHERE e.eventId STARTS WITH "
        "'github-issue-acme/repo1-1' RETURN e.eventId ORDER BY e.eventId"
    ).result_set
    assert sorted(r[0] for r in rows) == [
        "github-issue-acme/repo1-1-closed",
        "github-issue-acme/repo1-1-closed-2",
        "github-issue-acme/repo1-1-created",
        "github-issue-acme/repo1-1-reopened",
    ]
    stage, slot, is_closed, _ = _object_position(
        proj, "github-issue-acme/repo1-1")
    assert (stage, slot, is_closed) == ("done", "terminal", True)


def test_replay_reuses_journal_and_dedups_existing_nodes(sdk, monkeypatch) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    calls: list[tuple[str, str, bool]] = []
    orig = sdk._apply_and_journal

    def _spy(proj, event, *, journal=True):
        calls.append((str(event.get("type")), str(event.get("eventId") or
                      event.get("id") or ""), bool(journal)))
        return orig(proj, event, journal=journal)

    monkeypatch.setattr(sdk, "_apply_and_journal", _spy)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    first_calls = list(calls)
    assert first_calls and all(flag for _t, _i, flag in first_calls)
    cursor_first = dict(_connector_row(cp)["sync_cursor"])
    proj = sdk._get_proj()
    counts = _node_counts(proj)

    calls.clear()
    # Items strictly older than the committed cursor timestamp are skipped
    # even with empty states (without the cursor filter they would re-emit a
    # creation event).
    _connector_row(cp)["sync_cursor"] = {
        **cursor_first, "issues_updated_at": "2026-07-19T12:00:01Z",
        "issues_number": 99, "states": {},
    }
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    steady = worker.run_one(T0)
    assert steady is not None and steady.status == "done"
    job_latest = cp.tables["connector_sync_jobs"][-1]
    assert job_latest["result"]["events_seen"] == 0
    assert calls == []

    # Re-emit from an empty cursor: every existing node is re-folded with
    # journal=False (no journal growth, no duplicates).
    _connector_row(cp)["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    assert calls and all(not flag for _t, _i, flag in calls)
    # The frozen `-created` Event is never re-folded on replay.
    assert not any(t == "EventRecorded" for t, _i, _f in calls)
    assert _node_counts(proj) == counts


def test_erasure_gate_withholds_events_and_scope_props_reach_sweep(sdk) -> None:
    from tortoise.connectors.analytic_base import (
        _entity_in_erasure_scope,
        _sweep_coordinate_entities,
    )

    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()
    logical_key = f"github:{CONN}"
    swept = _sweep_coordinate_entities(sdk, "issue:acme/repo1#1")
    swept_ids = {nid for nid, _props in swept}
    expected_ids = {
        "github-issue-acme/repo1-1",
        "github-issue-acme/repo1-1-created",
    }
    source_id = proj.g.query(
        "MATCH (s:Source) WHERE s.url = $url RETURN s.id",
        params={"url": f"https://github.com/{REPO}/issues/1"},
    ).result_set[0][0]
    expected_ids.add(str(source_id))
    assert expected_ids <= swept_ids, (
        f"every event-feed-created node (incl. Source) must be sweepable; "
        f"missing {sorted(expected_ids - swept_ids)}")
    assert proj.g.query(
        "MATCH (s:Subject {id:'github-user:alice'}) "
        "RETURN s.externalCoordinate").result_set[0][0] is None
    for _nid, props in swept:
        ok, why = _entity_in_erasure_scope(
            props, org_id=ORG, connector_id=CONN,
            logical_source_key=logical_key,
            external_coordinate="issue:acme/repo1#1",
            admission_scope="org:default",
        )
        assert ok, why
    assert tuple(proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN o.externalCoordinate, o.orgId, o.connectorId"
    ).result_set[0]) == ("issue:acme/repo1#1", ORG, CONN)

    # A tombstoned coordinate is withheld and nothing new lands for it.
    cp.tables["connector_erasure_tombstones"] = [{
        "id": "tomb-issue-1", "org_id": ORG, "connector_id": CONN,
        "logical_source_key": logical_key,
        "external_coordinate": "issue:acme/repo1#1",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    }]
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    _connector_row(cp)["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_withheld == 1
    assert outcome.events_admitted == 0
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-closed'}) "
        "RETURN count(e)").result_set[0][0] == 0


def test_first_observed_closed_reopen_close_with_lost_states(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-created'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.issue.closed"

    # Lost states while reopening: the emitted transition must carry the
    # reopened kind, not the creation record's open kind.
    _connector_row(cp)["sync_cursor"]["states"] = {}
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-reopened'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.issue.reopened"

    # States map lost again; the second close must mint `-closed`, not be
    # swallowed by the closed-kind `-created` event.
    cursor = dict(_connector_row(cp)["sync_cursor"])
    cursor["states"] = {}
    _connector_row(cp)["sync_cursor"] = cursor
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-22T08:00:00Z",
        updated_at="2026-07-22T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-closed'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.issue.closed"
    stage, slot, is_closed, _ = _object_position(
        proj, "github-issue-acme/repo1-1")
    assert (stage, slot, is_closed) == ("done", "terminal", True)


def test_changed_existing_records_are_journaled_for_rebuild_parity(
    sdk, monkeypatch,
) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    calls: list[tuple[str, str, bool]] = []
    orig = sdk._apply_and_journal

    def _spy(proj, event, *, journal=True):
        calls.append((str(event.get("type")), str(event.get("eventId") or
                      event.get("id") or ""), bool(journal)))
        return orig(proj, event, journal=journal)

    monkeypatch.setattr(sdk, "_apply_and_journal", _spy)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    cursor_open = dict(_connector_row(cp)["sync_cursor"])
    calls.clear()
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    # The changed Object and the new closed Event are journaled.
    by_id = {ident: flag for _t, ident, flag in calls}
    assert by_id.get("github-issue-acme/repo1-1-closed") is True
    assert by_id.get("github-issue-acme/repo1-1") is True

    # Re-running the same close record from the old cursor is journal-quiet
    # (unchanged Object/Event re-fold with journal=False).
    calls.clear()
    _connector_row(cp)["sync_cursor"] = cursor_open
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    assert calls and all(flag is False for _t, _i, flag in calls)


def test_post_write_tombstone_compensation_preserves_allowed_peer(
    sdk, monkeypatch,
) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
        _issue(2, state="open", updated_at="2026-07-19T12:01:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    logical_key = f"github:{CONN}"
    orig = sdk._apply_and_journal
    injected = {"done": False}

    def _late_tombstone(proj, event, *, journal=True):
        result = orig(proj, event, journal=journal)
        if not injected["done"]:
            injected["done"] = True
            cp.tables.setdefault("connector_erasure_tombstones", []).append({
                "id": "tomb-late-event", "org_id": ORG,
                "connector_id": CONN, "logical_source_key": logical_key,
                "external_coordinate": "issue:acme/repo1#1",
                "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
            })
        return result

    monkeypatch.setattr(sdk, "_apply_and_journal", _late_tombstone)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_withheld == 1
    assert outcome.events_admitted == 1
    assert outcome.events_created == 1
    proj = sdk._get_proj()
    # Blocked issue #1's own nodes are gone.
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-created'}) "
        "RETURN count(e)").result_set[0][0] == 0
    assert proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN count(o)").result_set[0][0] == 0
    # Allowed peer issue #2 keeps its Event and the shared author Subject.
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-2-created'}) "
        "RETURN count(e)").result_set[0][0] == 1
    assert proj.g.query(
        "MATCH (s:Subject {id:'github-user:alice'}) "
        "RETURN count(s)").result_set[0][0] == 1
    # The job result is internally consistent: admitted + withheld == seen.
    job = next(j for j in cp.tables["connector_sync_jobs"]
               if j.get("status") == "done")
    assert job["result"]["events_seen"] == 2
    assert (job["result"]["events_admitted"]
            + job["result"]["events_withheld"]) == 2
    assert job["result"]["events_created"] + job["result"]["events_deduped"] == (
        job["result"]["events_admitted"])


def test_post_write_compensation_fails_closed_without_deleter(
    sdk, monkeypatch,
) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    logical_key = f"github:{CONN}"
    orig = sdk._apply_and_journal
    injected = {"done": False}

    def _late_tombstone(proj, event, *, journal=True):
        result = orig(proj, event, journal=journal)
        if not injected["done"]:
            injected["done"] = True
            cp.tables.setdefault("connector_erasure_tombstones", []).append({
                "id": "tomb-late", "org_id": ORG, "connector_id": CONN,
                "logical_source_key": logical_key,
                "external_coordinate": "issue:acme/repo1#1",
                "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
            })
        return result

    monkeypatch.setattr(sdk, "_apply_and_journal", _late_tombstone)
    monkeypatch.setattr(sdk, "delete_knowledge", None)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None
    assert outcome.status == "dead_letter"
    assert outcome.error and "admission_door_cannot_compensate_erasure" in outcome.error
    # The durable ledger row remains for a retry to clean the orphaned nodes.
    assert cp.tables.get("connector_sync_admitted_points")

def test_webhook_connector_lookup_failure_fails_closed(sdk, monkeypatch) -> None:
    cp = _cp()
    worker = _worker(cp, sdk, _FakeGitHub(issues=[]))

    def _boom(*_args, **_kwargs):
        raise RuntimeError("control plane down")

    monkeypatch.setattr("tortoise.supabase_control.connector_by_id", _boom)
    result = _deliver_webhook(
        worker, event_type="issues",
        payload={"action": "closed", "repository": {"full_name": REPO},
                 "issue": {"number": 1}},
        delivery="lookup-fail")
    assert result["status_code"] == 503
    assert result["accepted"] is False
    assert result["enqueued"] is False
    assert cp.tables["connector_sync_jobs"] == []


def test_same_second_check_run_completions_both_emit(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(
        issues=[_pr(7, state="open", updated_at="2026-07-20T08:00:00Z")],
        head_shas={7: "abc123"},
        check_runs={"abc123": []},
    )
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    shared_ts = "2026-07-20T08:05:00Z"
    adapter.check_runs["abc123"] = [
        {"id": 9003, "name": "job-a", "status": "completed",
         "conclusion": "success", "completed_at": shared_ts,
         "html_url": "https://github.com/acme/repo1/runs/9003"},
        {"id": 9004, "name": "job-b", "status": "completed",
         "conclusion": "failure", "completed_at": shared_ts,
         "html_url": "https://github.com/acme/repo1/runs/9004"},
    ]
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_created == 2
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (e:Event) WHERE e.eventKind = 'github.check_run.completed' "
        "RETURN e.eventId ORDER BY e.eventId").result_set
    assert sorted(r[0] for r in rows) == [
        "github-check-run-acme/repo1-9003-success",
        "github-check-run-acme/repo1-9004-failure",
    ]
    # A later poll emits neither (watermark + seen key).
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    steady = worker.run_one(T0)
    assert steady is not None and steady.events_created == 0
    assert steady.events_deduped == 0
    assert proj.g.query(
        "MATCH (e:Event) WHERE e.eventKind = 'github.check_run.completed' "
        "RETURN count(e)").result_set[0][0] == 2


def test_check_run_poll_bounds_fanout_to_window(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(
        issues=[_pr(7, state="open", updated_at="2026-07-20T08:00:00Z")],
        head_shas={7: "abc123",
                   **{200 + i: f"boundedsha{i}" for i in range(120)}},
        check_runs={"abc123": []},
    )
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    cursor = dict(_connector_row(cp)["sync_cursor"])
    assert len(cursor["check_run_shas"]) == 100
    check_run_calls = [p for p in adapter.api_calls if "/check-runs" in p]
    assert len(check_run_calls) == 10  # bounded primary+rotated scan window
    # Subsequent polls rotate the rest of the watched set (a new SHA set is
    # scanned; the offset is not frozen).
    adapter.api_calls.clear()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    rotated = [p for p in adapter.api_calls if "/check-runs" in p]
    assert len(rotated) <= 10
    assert set(rotated) - set(check_run_calls)
    assert _connector_row(cp)["sync_cursor"]["check_run_scan_offset"] != 0


def test_event_feed_journal_rebuild_parity(tmp_path) -> None:
    from tortoise.sdk import TortoiseSDK

    db = tmp_path / "feed_journal.db"
    events = tmp_path / "events"
    events.mkdir()
    jsdk = TortoiseSDK(str(db), event_log_path=str(events / "events.jsonl"))
    try:
        cp = _cp()
        adapter = _FakeGitHub(issues=[
            _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
            _pr(7, state="open", updated_at="2026-07-19T12:00:00Z"),
        ])
        worker = _worker(cp, jsdk, adapter)
        assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
        assert worker.run_one(T0).status == "done"
        adapter.issues = [
            _issue(1, state="closed", closed_at="2026-07-20T08:00:00Z",
                   updated_at="2026-07-20T08:00:00Z"),
            _pr(7, state="closed", updated_at="2026-07-20T09:00:00Z",
                merged_at="2026-07-20T09:00:00Z"),
        ]
        assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
        assert worker.run_one(T0).status == "done"
        proj = jsdk._get_proj()
        assert _object_position(proj, "github-issue-acme/repo1-1")[:3] == (
            "done", "terminal", True)
        assert proj.g.query(
            "MATCH (e:Event {eventId:'github-pr-acme/repo1-7'}) "
            "RETURN e.eventKind").result_set[0][0] == "github.pr.merged"
        # Rebuild from the journal preserves the close, merged PR and terminal
        # worldview (changed existing records were journaled).
        proj.rebuild_all(str(events), confirm_destructive=True)
        assert _object_position(proj, "github-issue-acme/repo1-1")[:3] == (
            "done", "terminal", True)
        assert proj.g.query(
            "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-created'}) "
            "RETURN e.eventKind").result_set[0][0] == "github.issue.open"
        assert proj.g.query(
            "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-closed'}) "
            "RETURN e.eventKind").result_set[0][0] == "github.issue.closed"
        assert proj.g.query(
            "MATCH (e:Event {eventId:'github-pr-acme/repo1-7'}) "
            "RETURN e.eventKind").result_set[0][0] == "github.pr.merged"
    finally:
        jsdk.close()


def test_lost_state_reopen_preserves_existing_reopened_kind(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()
    # States evicted while the issue stays open after a later edit.
    cursor = dict(_connector_row(cp)["sync_cursor"])
    cursor["states"] = {}
    _connector_row(cp)["sync_cursor"] = cursor
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T09:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    quiet = worker.run_one(T0)
    assert quiet is not None and quiet.status == "done"
    assert quiet.events_created == 0
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-reopened'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.issue.reopened"
    assert proj.g.query(
        "MATCH (e:Event) WHERE e.eventId STARTS WITH "
        "'github-issue-acme/repo1-1' RETURN count(e)").result_set[0][0] == 3


def test_build_connector_event_worker_registers_github_adapter(sdk) -> None:
    cp = _cp()
    worker = build_connector_event_worker(
        cp, sdk_factory=lambda **_: sdk, worker_id="w-built", clock=lambda: T0)
    adapter = worker.get_adapter("github")
    assert isinstance(adapter, GitHubConnector)
    assert adapter.provider == "github"


def test_new_head_check_run_completed_before_scan_still_emits(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(
        issues=[_pr(7, state="open", updated_at="2026-07-20T08:00:00Z")],
        head_shas={7: "abc123"},
        check_runs={"abc123": []},
    )
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    # A brand-new head SHA appears with an already-completed check run; global
    # baseline is done, so this must emit (not be silently baselined).
    adapter.issues.append(_pr(
        8, state="open", updated_at="2026-07-20T08:30:00Z"))
    adapter.head_shas[8] = "newsha8"
    adapter.check_runs["newsha8"] = [{
        "id": 9100, "name": "new-ci", "status": "completed",
        "conclusion": "success", "started_at": "2026-07-20T07:40:00Z",
        "completed_at": "2026-07-20T07:50:00Z",
        "html_url": "https://github.com/acme/repo1/runs/9100",
        "head_sha": "newsha8",
    }]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-check-run-acme/repo1-9100-success'}) "
        "RETURN count(e)").result_set[0][0] == 1


def test_reopen_replay_after_edit_does_not_duplicate(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    cursor_pre_reopen = dict(_connector_row(cp)["sync_cursor"])
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()
    # Retry from the pre-reopen cursor after a later edit changes updated_at:
    # the existing reopen occurrence dedups instead of minting `-reopened-2`.
    _connector_row(cp)["sync_cursor"] = cursor_pre_reopen
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T09:30:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    assert proj.g.query(
        "MATCH (e:Event) WHERE e.eventId STARTS WITH "
        "'github-issue-acme/repo1-1-reopened' RETURN e.eventId"
    ).result_set == [["github-issue-acme/repo1-1-reopened"]]


def test_first_observed_closed_reclosed_distinct_occurrence(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    cursor = dict(_connector_row(cp)["sync_cursor"])
    cursor["states"] = {}
    _connector_row(cp)["sync_cursor"] = cursor
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-22T08:00:00Z",
        updated_at="2026-07-22T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_created == 1
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-closed'}) "
        "RETURN e.endedAt").result_set[0][0] == "2026-07-22T08:00:00Z"
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-created'}) "
        "RETURN e.endedAt").result_set[0][0] == "2026-07-20T08:00:00Z"


def test_pre_write_cleanup_deletes_crashed_attempt_residue(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()
    # Simulate a crashed prior attempt: ledger row retained for the issue
    # Object, then the coordinate is tombstoned before the retry.
    coord_hash = hashlib.sha256(b"issue:acme/repo1#1").hexdigest()
    cp.tables["connector_sync_admitted_points"] = [{
        "id": "adm-event-1", "job_id": "dead-job", "org_id": ORG,
        "connector_id": CONN, "external_coordinate": coord_hash,
        "point_id": "github-issue-acme/repo1-1",
        "created_at": T0.isoformat(),
    }]
    cp.tables["connector_erasure_tombstones"] = [{
        "id": "tomb-1", "org_id": ORG, "connector_id": CONN,
        "logical_source_key": f"github:{CONN}",
        "external_coordinate": "issue:acme/repo1#1",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    }]
    _connector_row(cp)["sync_cursor"] = None
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-19T12:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_withheld == 1
    assert proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN count(o)").result_set[0][0] == 0
    assert cp.tables["connector_sync_admitted_points"] == []


def test_post_write_tombstone_removes_mutation_to_preexisting_node(
    sdk, monkeypatch,
) -> None:
    cp = _cp()
    proj = sdk._get_proj()
    issue_open = _issue(1, state="open", updated_at="2026-07-19T12:00:00Z")
    obj = github_map.issue_to_object(issue_open, REPO, include_canonical=True)
    ev = github_map.issue_to_event(issue_open, REPO)
    assert obj is not None and ev is not None
    sdk._apply_and_journal(proj, obj)
    sdk._apply_and_journal(proj, ev)
    adapter = _FakeGitHub(issues=[_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")])
    worker = _worker(cp, sdk, adapter)
    orig = sdk._apply_and_journal
    injected = {"done": False}

    def _late(proj_arg, event, *, journal=True):
        result = orig(proj_arg, event, journal=journal)
        if not injected["done"]:
            injected["done"] = True
            cp.tables.setdefault("connector_erasure_tombstones", []).append({
                "id": "tomb-late", "org_id": ORG, "connector_id": CONN,
                "logical_source_key": f"github:{CONN}",
                "external_coordinate": "issue:acme/repo1#1",
                "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
            })
        return result

    monkeypatch.setattr(sdk, "_apply_and_journal", _late)
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_withheld == 1
    assert outcome.events_admitted == 0
    # The blocked close mutation to the pre-existing Object is compensated.
    assert proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN count(o)").result_set[0][0] == 0
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-closed'}) "
        "RETURN count(e)").result_set[0][0] == 0


def test_ingress_prefers_connector_credential_secret_over_env(
    sdk, monkeypatch,
) -> None:
    from tortoise.crypto import encrypt_token

    cp = _cp()
    _connector_row(cp)["credential_enc"] = encrypt_token(
        json.dumps({"webhook_secret": "tenant-secret"}))
    worker = _worker(cp, sdk, _FakeGitHub(issues=[]))
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "global-secret")
    payload = {"action": "closed", "repository": {"full_name": REPO},
               "issue": {"number": 1}}
    body = json.dumps(payload, separators=(",", ":")).encode()
    ingress = EventFeedIngress(worker)

    def _deliver(secret_value: str, delivery: str) -> dict:
        return ingress.handle_webhook(
            org_id=ORG, connector_id=CONN, source_type="github",
            event_type="issues", payload=payload,
            headers={"X-GitHub-Event": "issues",
                     "X-GitHub-Delivery": delivery,
                     "X-Hub-Signature-256": _sign(secret_value, body)},
            body=body,
        )

    tenant = _deliver("tenant-secret", "tenant-ok")
    assert tenant["accepted"] is True and tenant["enqueued"] is True
    global_delivery = _deliver("global-secret", "global-bad")
    assert global_delivery["status_code"] == 403
    assert global_delivery["enqueued"] is False


def test_lost_state_second_close_overwrite_guard(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    # Lose states before the second close: conversion path must mint
    # `-closed-2` and leave the first `-closed` node untouched.
    cursor = dict(_connector_row(cp)["sync_cursor"])
    cursor["states"] = {}
    _connector_row(cp)["sync_cursor"] = cursor
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-22T08:00:00Z",
        updated_at="2026-07-22T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    proj = sdk._get_proj()
    rows = {
        str(r[0]): r[1] for r in proj.g.query(
            "MATCH (e:Event) WHERE e.eventId IN "
            "['github-issue-acme/repo1-1-closed', "
            "'github-issue-acme/repo1-1-closed-2'] "
            "RETURN e.eventId, e.endedAt").result_set
    }
    assert rows == {
        "github-issue-acme/repo1-1-closed": "2026-07-20T08:00:00Z",
        "github-issue-acme/repo1-1-closed-2": "2026-07-22T08:00:00Z",
    }


def test_out_of_order_check_run_completion_is_not_dropped(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(
        issues=[_pr(7, state="open", updated_at="2026-07-20T08:00:00Z")],
        head_shas={7: "abc123"},
        check_runs={"abc123": []},
    )
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.check_runs["abc123"] = [{
        "id": 9200, "name": "job-late", "status": "completed",
        "conclusion": "success", "completed_at": "2026-07-20T09:00:00Z",
        "html_url": "https://github.com/acme/repo1/runs/9200",
    }]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).events_created == 1
    # A late-delivered completion with an EARLIER completed_at must still emit.
    adapter.check_runs["abc123"].append({
        "id": 9201, "name": "job-early", "status": "completed",
        "conclusion": "failure", "completed_at": "2026-07-20T08:30:00Z",
        "html_url": "https://github.com/acme/repo1/runs/9201",
    })
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    late = worker.run_one(T0)
    assert late is not None and late.status == "done"
    assert late.events_created == 1
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-check-run-acme/repo1-9201-failure'}) "
        "RETURN count(e)").result_set[0][0] == 1


def test_historical_check_runs_beyond_first_scan_window_are_baselined(
    sdk,
) -> None:
    cp = _cp()
    head_shas = {7: "sha0",
                 **{100 + i: f"sha{i + 1:02d}" for i in range(11)}}
    # 12 SHAs; lexical sort puts sha11 last so the first poll's bounded window
    # (10 SHAs) does not scan it. Its historical run must still be suppressed
    # when the pending-baseline scan reaches it on a later poll.
    adapter = _FakeGitHub(
        issues=[_pr(7, state="open", updated_at="2026-07-20T08:00:00Z")],
        head_shas=head_shas,
        check_runs={"sha11": [
            {
                "id": 9300, "name": "old-job", "status": "completed",
                "conclusion": "success",
                "completed_at": "2026-07-20T07:00:00Z",
                "html_url": "https://github.com/acme/repo1/runs/9300",
            },
            {
                "id": 9250, "name": "boundary-job", "status": "completed",
                "conclusion": "success",
                "completed_at": "2026-07-20T08:00:00Z",
                "html_url": "https://github.com/acme/repo1/runs/9250",
            },
            {
                "id": 9400, "name": "new-job", "status": "completed",
                "conclusion": "success",
                "completed_at": "2026-07-20T09:00:00Z",
                "html_url": "https://github.com/acme/repo1/runs/9400",
            },
        ]},
    )
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    third = worker.run_one(T0)
    assert third is not None and third.status == "done"
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-check-run-acme/repo1-9300-success'}) "
        "RETURN count(e)").result_set[0][0] == 0
    # Same instant expressed with a Z suffix (vs +00:00 baseline) is still
    # historical and suppressed.
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-check-run-acme/repo1-9250-success'}) "
        "RETURN count(e)").result_set[0][0] == 0
    # A completion newer than the baseline instant on the same pending SHA is
    # genuine and must emit (not be suppressed as baseline).
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-check-run-acme/repo1-9400-success'}) "
        "RETURN count(e)").result_set[0][0] == 1
    assert "sha11" not in _connector_row(cp)["sync_cursor"][
        "check_run_pending_baseline_shas"]


def test_indexer_reopened_event_dedups_without_reopened_2(sdk) -> None:
    proj = sdk._get_proj()
    repo = REPO
    issue_open = _issue(1, state="open", updated_at="2026-07-19T12:00:00Z")
    issue_closed = _issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")
    issue_reopened = _issue(
        1, state="open", updated_at="2026-07-21T08:00:00Z")
    obj = github_map.issue_to_object(issue_open, repo, include_canonical=True)
    created = github_map.issue_to_event(issue_open, repo)
    closed = github_map.issue_to_event(
        issue_closed, repo, previous_state="open")
    reopened = github_map.issue_to_event(
        issue_reopened, repo, previous_state="closed")
    subjects, _ = github_map.issue_to_subjects(issue_open)
    assert obj and created and closed and reopened
    sdk._apply_and_journal(proj, obj)
    for subject in subjects:
        sdk._apply_and_journal(proj, subject)
    sdk._apply_and_journal(proj, created)
    sdk._apply_and_journal(proj, closed)
    sdk._apply_and_journal(proj, reopened)
    counts_before = _node_counts(proj)

    cp = _cp()
    adapter = _FakeGitHub(issues=[issue_reopened])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_created == 0
    assert proj.g.query(
        "MATCH (e:Event) WHERE e.eventId STARTS WITH "
        "'github-issue-acme/repo1-1-reopened' RETURN e.eventId"
    ).result_set == [["github-issue-acme/repo1-1-reopened"]]
    assert _node_counts(proj) == counts_before


def test_same_second_lower_number_update_is_not_dropped(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(5, state="open", updated_at="2026-07-19T12:00:00Z"),
        _issue(10, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    # Issue #5 closes at the SAME second the cursor advanced past #10.
    adapter.issues = [
        _issue(5, state="closed", closed_at="2026-07-19T12:00:00Z",
               updated_at="2026-07-19T12:00:00Z"),
        _issue(10, state="open", updated_at="2026-07-19T12:00:00Z"),
    ]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_created == 1
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-5-closed'}) "
        "RETURN e.eventKind").result_set[0][0] == "github.issue.closed"


def test_webhook_secret_decrypt_failure_fails_closed(sdk, monkeypatch) -> None:
    cp = _cp()
    _connector_row(cp)["credential_enc"] = "ciphertext-that-fails"
    worker = _worker(cp, sdk, _FakeGitHub(issues=[]))
    payload = {"action": "closed", "repository": {"full_name": REPO},
               "issue": {"number": 1}}
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "decrypt-fail",
        "X-Hub-Signature-256": _sign("global-secret", body),
    }
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "global-secret")

    def _boom(*_a, **_k):
        raise RuntimeError("kms down")

    monkeypatch.setattr("tortoise.crypto.decrypt_token_for", _boom)
    result = EventFeedIngress(worker).handle_webhook(
        org_id=ORG, connector_id=CONN, source_type="github",
        event_type="issues", payload=payload, headers=headers, body=body,
    )
    assert result["status_code"] == 503
    assert result["reason"] == "connector_secret_decrypt_failed"
    assert result["accepted"] is False and result["enqueued"] is False
    assert cp.tables["connector_sync_jobs"] == []


def test_blocked_single_event_preserves_shared_subject(sdk, monkeypatch) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    proj = sdk._get_proj()
    # Pre-existing shared actor with a different subjectKind (the reviewer
    # repro shape) must survive a blocked single-event compensation.
    sdk._apply_and_journal(proj, {
        "type": "SubjectAdded", "id": "github-user:alice",
        "name": "alice", "subject_kind": "other",
    })
    orig = sdk._apply_and_journal
    injected = {"done": False}

    def _late(proj_arg, event, *, journal=True):
        result = orig(proj_arg, event, journal=journal)
        if not injected["done"]:
            injected["done"] = True
            cp.tables.setdefault("connector_erasure_tombstones", []).append({
                "id": "tomb-late", "org_id": ORG, "connector_id": CONN,
                "logical_source_key": f"github:{CONN}",
                "external_coordinate": "issue:acme/repo1#1",
                "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
            })
        return result

    monkeypatch.setattr(sdk, "_apply_and_journal", _late)
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_withheld == 1
    assert proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN count(o)").result_set[0][0] == 0
    # The shared actor Subject survives erasure of one coordinate AND keeps
    # its pre-existing content (no mutation, no journaled overwrite).
    rows = proj.g.query(
        "MATCH (s:Subject {id:'github-user:alice'}) "
        "RETURN count(s), s.subjectKind").result_set
    assert rows[0][0] == 1
    assert rows[0][1] == "other"


def test_check_run_webhook_scans_watched_set_for_rotated_sha(sdk) -> None:
    cp = _cp()
    head_shas = {7: "sha0",
                 **{100 + i: f"rsha{i + 1:02d}" for i in range(25)}}
    target_sha = "zzzz-target"
    head_shas[200] = target_sha
    adapter = _FakeGitHub(
        issues=[_pr(7, state="open", updated_at="2026-07-20T08:00:00Z")],
        head_shas=head_shas,
        check_runs={target_sha: []},
    )
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.check_runs[target_sha] = [{
        "id": 9500, "name": "late-job", "status": "completed",
        "conclusion": "failure", "completed_at": "2026-07-20T09:00:00Z",
        "html_url": "https://github.com/acme/repo1/runs/9500",
    }]
    payload = {
        "action": "completed",
        "repository": {"full_name": REPO},
        "check_run": {"id": 9500, "conclusion": "failure"},
    }
    assert _deliver_webhook(
        worker, event_type="check_run", payload=payload,
        delivery="delivery-rotated")["enqueued"] is True
    healed = worker.run_one(T0)
    assert healed is not None and healed.status == "done"
    assert healed.events_created == 1
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-check-run-acme/repo1-9500-failure'}) "
        "RETURN count(e)").result_set[0][0] == 1


def test_non_json_credential_fails_closed_not_503(sdk, monkeypatch) -> None:
    from tortoise.crypto import encrypt_token

    cp = _cp()
    _connector_row(cp)["credential_enc"] = encrypt_token("opaque-token")
    worker = _worker(cp, sdk, _FakeGitHub(issues=[]))
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "global-secret")
    payload = {"action": "closed", "repository": {"full_name": REPO},
               "issue": {"number": 1}}
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "non-json-cred",
        "X-Hub-Signature-256": _sign("global-secret", body),
    }
    result = EventFeedIngress(worker).handle_webhook(
        org_id=ORG, connector_id=CONN, source_type="github",
        event_type="issues", payload=payload, headers=headers, body=body,
    )
    # A credential exists but has no per-connector webhook_secret: fail
    # closed (403), never accept the deployment-wide secret and never 503.
    assert result["status_code"] == 403
    assert result["enqueued"] is False
    # Without a credential, the deployment-wide secret still works (#324).
    del _connector_row(cp)["credential_enc"]
    ok = EventFeedIngress(worker).handle_webhook(
        org_id=ORG, connector_id=CONN, source_type="github",
        event_type="issues", payload=payload, headers=headers, body=body,
    )
    assert ok["enqueued"] is True

def test_fallback_delivery_key_varies_across_transitions() -> None:
    gh = _FakeGitHub()
    base = {
        "action": "closed", "repository": {"full_name": REPO},
        "issue": {"number": 1, "updated_at": "2026-07-20T08:00:00Z",
                  "closed_at": "2026-07-20T08:00:00Z"},
    }
    later = {
        "action": "closed", "repository": {"full_name": REPO},
        "issue": {"number": 1, "updated_at": "2026-07-22T08:00:00Z",
                  "closed_at": "2026-07-22T08:00:00Z"},
    }
    n1 = gh.parse_webhook(event_type="issues", payload=base, headers={})
    n1b = gh.parse_webhook(event_type="issues", payload=base, headers={})
    n2 = gh.parse_webhook(event_type="issues", payload=later, headers={})
    assert n1 is not None and n2 is not None and n1b is not None
    assert n1.delivery_key != n2.delivery_key
    assert [n1.delivery_key] == [n1b.delivery_key]


def test_stale_cursor_reopen_replay_after_later_close_is_deduped(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    cursor_pre_reopen = dict(_connector_row(cp)["sync_cursor"])
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-22T08:00:00Z",
        updated_at="2026-07-22T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()
    # Replaying the pre-reopen cursor after a later close must dedup and leave
    # the issue closed (no spurious -reopened-2 / state flip).
    _connector_row(cp)["sync_cursor"] = cursor_pre_reopen
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T09:30:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    props_before = proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN properties(o)").result_set[0][0]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    assert proj.g.query(
        "MATCH (e:Event) WHERE e.eventId STARTS WITH "
        "'github-issue-acme/repo1-1-reopened' RETURN e.eventId"
    ).result_set == [["github-issue-acme/repo1-1-reopened"]]
    state = proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN o.isClosed, o.pipelineSlot, o.pipelineStageId"
    ).result_set
    assert state == [[True, "terminal", "done"]]
    props_after = proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN properties(o)").result_set[0][0]
    assert props_after == props_before


def test_stale_cursor_created_replay_after_close_does_not_drift_object(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()
    props_before = proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN properties(o)").result_set[0][0]
    # Replay from an empty pre-creation cursor: the old open item is emitted as
    # the -created lifecycle event and must not drift Object canonical state.
    _connector_row(cp)["sync_cursor"] = {}
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-19T12:30:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    props_after = proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN properties(o)").result_set[0][0]
    assert props_after == props_before
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-created'}) "
        "RETURN count(e)").result_set[0][0] == 1


def test_stale_open_replay_after_first_observed_closed_is_deduped(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="closed", closed_at="2026-07-20T08:00:00Z",
               updated_at="2026-07-20T08:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()
    props_before = proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN properties(o)").result_set[0][0]
    # Replay an earlier open snapshot against a graph whose only close lives on
    # the -created record: no reopen event, no canonical drift.
    _connector_row(cp)["sync_cursor"] = {}
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-19T12:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    assert proj.g.query(
        "MATCH (e:Event) WHERE e.eventId STARTS WITH "
        "'github-issue-acme/repo1-1-reopened' RETURN count(e)"
    ).result_set[0][0] == 0
    props_after = proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN properties(o)").result_set[0][0]
    assert props_after == props_before


def test_stale_closed_snapshot_before_later_reopen_does_not_drift_object(
    sdk,
) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    cursor_pre_close = dict(_connector_row(cp)["sync_cursor"])
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()
    props_before = proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN properties(o)").result_set[0][0]
    # Replay a closed snapshot whose updated_at is after the old close but
    # before the later reopen: it is stale vs the newer reopen transition.
    _connector_row(cp)["sync_cursor"] = cursor_pre_close
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T09:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert replay.events_created == 0
    props_after = proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN properties(o)").result_set[0][0]
    assert props_after == props_before
    assert proj.g.query(
        "MATCH (o:Object {id:'github-issue-acme/repo1-1'}) "
        "RETURN o.isClosed, o.pipelineSlot").result_set == [[False, "active"]]


def test_same_second_genuine_reopen_after_close_is_not_swallowed(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(issues=[
        _issue(1, state="open", updated_at="2026-07-19T12:00:00Z"),
    ])
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-20T08:00:00Z",
        updated_at="2026-07-20T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-21T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    adapter.issues = [_issue(
        1, state="closed", closed_at="2026-07-22T08:00:00Z",
        updated_at="2026-07-22T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    # Genuine reopen in the same second as the close must mint a new event.
    adapter.issues = [_issue(
        1, state="open", updated_at="2026-07-22T08:00:00Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_created == 1
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-issue-acme/repo1-1-reopened-2'}) "
        "RETURN count(e)").result_set[0][0] == 1


def test_second_connector_lookup_failure_fails_closed_503(
    sdk, monkeypatch,
) -> None:
    cp = _cp()
    worker = _worker(cp, sdk, _FakeGitHub(issues=[]))
    from tortoise import supabase_control as sc
    monkeypatch.setattr(
        sc, "connector_by_id_with_secret",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    payload = {"action": "closed", "repository": {"full_name": REPO},
               "issue": {"number": 1}}
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "second-lookup-fail",
        "X-Hub-Signature-256": _sign("test-secret", body),
    }
    result = EventFeedIngress(worker).handle_webhook(
        org_id=ORG, connector_id=CONN, source_type="github",
        event_type="issues", payload=payload, headers=headers, body=body,
    )
    assert result["status_code"] == 503
    assert result["accepted"] is False
    assert result["enqueued"] is False
    assert cp.tables["connector_sync_jobs"] == []


def test_check_run_completion_after_pr_closes_is_recovered(sdk) -> None:
    cp = _cp()
    adapter = _FakeGitHub(
        issues=[_pr(7, state="open", updated_at="2026-07-20T08:00:00Z")],
        head_shas={7: "merge-sha"},
        check_runs={"merge-sha": []},
    )
    worker = _worker(cp, sdk, adapter)
    assert worker.enqueue(ORG, CONN, trigger="schedule", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    # PR merges/closes and disappears from pulls?state=open; its check run
    # completes afterwards and must still be polled from the retained SHA.
    adapter.issues = []
    adapter.head_shas.clear()
    adapter.check_runs["merge-sha"] = [{
        "id": 9500, "name": "post-merge", "status": "completed",
        "conclusion": "success", "started_at": "2026-07-20T08:01:00Z",
        "completed_at": "2026-07-20T08:02:00Z",
        "html_url": "https://github.com/acme/repo1/runs/9500",
        "head_sha": "merge-sha",
    }]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.events_created == 1
    proj = sdk._get_proj()
    assert proj.g.query(
        "MATCH (e:Event {eventId:'github-check-run-acme/repo1-9500-success'}) "
        "RETURN count(e)").result_set[0][0] == 1
