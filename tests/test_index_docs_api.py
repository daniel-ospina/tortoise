"""#1726 Slice 1 / D10 — hosted docs index job + Document-aware quota tests
(Task 9).

Hosted-API level (TestClient + real SDK on a temp store): POST /v1/index/docs
mirrors /v1/index/github (kind-scoped per-team single-flight, cross-team poll
404), the derived-constant documents gate (402 at cap where the points gate
would NOT fire; transcript excluded; NULL-kind Sources NOT counted — D10).
Under D10 a document is a :Source, so the boundary is
``documentKind IS NOT NULL AND <> 'transcript'``.
"""
from __future__ import annotations

import json
import os
import re

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("TORTOISE_ENCRYPTION_KEY",
                      "I2n-E3K857hF9ENLgrOZ8YBPkEB4tu4jyrb1aJMUtnI=")
os.environ.setdefault("GITHUB_CLIENT_ID", "test-client-id")
os.environ.setdefault("GITHUB_CLIENT_SECRET", "test-client-secret")

import time
from contextlib import suppress
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from tests._github_docs_mock import MockGitHubDocsTransport, gh_docs_entry
from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import require_answered, require_within, transport_wait_bound_s
from tortoise.hosted_api import (
    _ALLOWED_STATE_KEYS,
    _INDEX_JOBS,
    _ONBOARDING_DEFAULT_STATE,
    app,
)
from tortoise.indexer.github_docs import GitHubDocsIndexer
from tortoise.quota import QuotaExceededError, count_org_usage
from tortoise.sdk import TortoiseSDK

TEAM_A = "test-docs-team-a"


def _mk_files(*paths: str) -> tuple[list[dict], dict]:
    """docs/ tree entries + registered blobs for the given rel paths."""
    entries = [gh_docs_entry(p) for p in paths]
    blobs = {}
    for e in entries:
        blobs[e["sha"]] = (f"# {e['path']}\ncontent\n").encode()
    return entries, blobs


def _docs_tree(*, sha: str, entries: list[dict],
               repo: str = "acme/repo1") -> dict:
    return {repo: {"main": {"sha": sha, "entries": entries}}}


# ── fixtures ──────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    """Deterministic, fast embeddings (optional everywhere — None is fine)."""
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda *a, **k: None)


def _provision(db_path: str, *, org_id: str = TEAM_A,
               max_points: int | None = 10000) -> None:
    """Provision a Team node (mirrors hosted provision_tenant shape) with an
    encrypted GitHub token + org on the SAME temp store the TestClient
    fixture redirects all SDK construction to."""
    reg_sdk = TortoiseSDK(db_path=db_path, namespace="registry")
    from tortoise.crypto import encrypt_token
    reg_sdk._get_registry().query(
        "CREATE (t:Team {id:$id, name:$name, tier:'free', "
        "max_users:1, max_graphs:1, max_api_keys:2, "
        "max_points:$mp})",
        params={"id": org_id, "name": org_id, "mp": max_points},
    )
    reg_sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) "
        "SET t.github_token_enc=$tok, t.github_org=$org",
        params={"id": org_id,
                "tok": encrypt_token("fake-token"), "org": "acme"},
    )
    reg_sdk.close()


@pytest.fixture
def client(tmp_path):
    """TestClient with all SDK construction redirected to a temp store
    (unique team per test — the URI redirect honors the test-prefixed graph
    names verbatim)."""
    import uuid
    db_path = str(tmp_path / "docs-api.db")
    org_id = f"test-docs-{uuid.uuid4().hex[:10]}"

    from types import SimpleNamespace
    ctx = SimpleNamespace(tc=None, org_id=org_id, db_path=db_path)
    # #2127 wave 2: shared helper — patch __init__ → temp DB, #1950
    # TORTOISE_DB_PATH pin, close-then-clear at enter; pop-env → restore
    # __init__ → deterministic anchor close → clear overrides at exit.
    # Supersedes the inline _patched/clear/restore trio (no test passes
    # event_log_path kwargs — dropping them is a no-op here). _drain_jobs
    # runs INSIDE the patched context so in-flight jobs stay bound to THIS
    # fixture's store while it is still patched.
    with patched_tortoise_sdk(db_path):
        from tortoise.hosted_api import get_current_org
        app.dependency_overrides[get_current_org] = lambda: {
            "org_id": org_id, "tier": "free", "key_id": "k1",
            "legacy_full_access": True,
            "max_users": 1, "max_graphs": 1, "max_teams": 1,
            "max_points": 10000,
            "max_sessions": None,
        }
        _INDEX_JOBS.clear()
        with TestClient(app) as tc:
            ctx.tc = tc
            yield ctx
            _drain_jobs(tc)


@pytest.fixture
def provisioned(client, tmp_path):
    _provision(client.db_path, org_id=client.org_id)
    return client


@pytest.fixture
def ingest_base(tmp_path, monkeypatch):
    """A server-owned sandbox for staged docs (set before the job runs)."""
    base = str(tmp_path / "ingest")
    monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", base)
    return base


@pytest.fixture
def mock_github(monkeypatch, ingest_base):
    """Route the docs fetcher's fetch layer through the mock Contents API.
    Both resolved repos serve the same docs tree (multi-repo walk)."""
    entries, blobs = _mk_files("docs/README.md", "docs/guides/setup.md")
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1", "acme/repo2"],
        trees={
            "acme/repo1": {"main": {"sha": "tree-v1", "entries": entries}},
            "acme/repo2": {"main": {"sha": "tree-v1", "entries": entries}},
        },
        blobs=blobs)

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    return transport


def _team_sdk(client) -> TortoiseSDK:
    """Team-scoped SDK on the SAME temp store (namespace = org_id)."""
    return TortoiseSDK(db_path=client.db_path, namespace=client.org_id)


def _seed_documents(client, n: int, *, kind: str | None = "brief") -> None:
    """Seed n document Sources in the team graph (NULL kind when None).

    D10 (ONTOLOGY v3.15 §4.4): a document is a :Source keyed ``url``; the
    ``:Document`` label is retired. ``kind=None`` seeds a Source with NO
    ``documentKind`` — under D10 that is a session/connector/provenance node,
    not a document, and must not be metered by the documents cap.
    """
    sdk = _team_sdk(client)
    for i in range(n):
        if kind is None:
            sdk._get_proj().g.query(
                "CREATE (s:Source {url:$id, id:$id, title:$title})",
                params={"id": f"doc_seed_{i}", "title": f"seed {i}"})
        else:
            sdk._get_proj().g.query(
                "CREATE (s:Source {url:$id, id:$id, title:$title, documentKind:$dk})",
                params={"id": f"doc_seed_{i}", "title": f"seed {i}",
                        "dk": kind})
    sdk.close()


def _docs_count(client) -> int:
    return count_org_usage(client.org_id, "documents",
                            sdk=_team_sdk(client))


def _pump_until_midwalk(client, job_id: str, mid: dict,
                       *, timeout_s: float = 12.0) -> None:
    """Pump `GET /v1/index/docs/<id>` until the walk's mid-progress window is
    observed, recording `repos_processed`/`progress`/`repos_total` into `mid`.

    #5049 rule 1 + #8579 review P2: the pump-and-observe loop carries its own
    wall-clock budget in addition to the request's transport bound. Its expiry
    is a machine-load event — INCONCLUSIVE naming the budget — never the
    rule-1 `assert mid["seen"]` FAIL this used to raise. The request itself is
    converted through `require_answered`, and an ANSWERED error status is
    asserted, so a genuine 404/403 stays a FAIL (#8590 review P2).

    Replaces the dead `_wait_for` this file used to carry (unused at head and
    at base — #8579 review P2).
    """

    def _observe() -> bool:
        rp = require_answered(
            client.get(f"/v1/index/docs/{job_id}"),
            what=f"GET /v1/index/docs/{job_id} answered",
        )
        # #8590 review P2: an ANSWERED error (404/403) is not a non-answer —
        # assert it here (as `_poll_until._reached` does) so it stays a FAIL
        # instead of a load-event SKIP.
        assert rp.status_code == 200, rp.text
        body = rp.json()
        if (body.get("repos_processed", 0) >= 1
                and 0 < body.get("progress", 0) < 100):
            mid["seen"] = True
            mid["repos_processed"] = body["repos_processed"]
            mid["progress"] = body["progress"]
            mid["repos_total"] = body.get("repos_total", 0)
            return True
        return False

    require_within(
        _observe, timeout_s=timeout_s,
        what="mid-walk live progress on GET /v1/index/docs/<id>",
        diagnosis="_job() must write repos_processed/progress after each repo",
    )


def _drain_jobs(client, timeout_s: float = 5.0):
    deadline = time.time() + timeout_s
    while _INDEX_JOBS and time.time() < deadline:
        if all(j.get("status") in ("completed", "failed")
               for j in _INDEX_JOBS.values()):
            return
        with suppress(Exception):
            client.get("/v1/onboarding/state")
        time.sleep(0.02)


#: The index job's terminal statuses: `hosted_api` mints "started" and writes
#: exactly "completed"/"failed" (`_job(status=...)`). A body in this set either
#: MATCHES the expected status or is a determinate contradiction — never the
#: indeterminate "still working" state a load-driven deadline is allowed to
#: skip on.
_TERMINAL_JOB_STATUSES = ("completed", "failed")


def _poll_until(client, job_id: str, status: str, timeout_s: float | None = None):
    """Poll the docs index job; INCONCLUSIVE (never FAIL) on either deadline.

    TWO clocks meet here (#8579 review P2-2): the PRODUCT's transport wait bound
    (10 s) bounds ONE request — its refusal is `require_answered`'s to convert —
    while THIS deadline bounds the whole poll loop, so it must outlast a single
    request's bound or it decides the verdict first. The default is the product
    bound plus a 2 s margin; a caller may pass an explicit budget for a
    deterministic test.
    """
    budget = transport_wait_bound_s() + 2.0 if timeout_s is None else timeout_s
    observed: dict = {}

    def _reached() -> bool:
        r = require_answered(
            client.get(f"/v1/index/docs/{job_id}"),
            what=f"GET /v1/index/docs/{job_id} answered",
        )
        assert r.status_code == 200, r.text
        observed["body"] = r.json()
        observed_status = observed["body"]["status"]
        if observed_status != status and observed_status in _TERMINAL_JOB_STATUSES:
            # #8590 review P2 (fail-open): an ANSWERED terminal status that
            # CONTRADICTS the expected one is a determinate product
            # observation — the run already ended in a different terminal
            # state — not a machine-load event. Raising INSIDE the predicate
            # keeps the FAIL observation-triggered, never deadline-triggered;
            # a non-terminal body ("started") at the budget still expires
            # through `require_within` as INCONCLUSIVE.
            raise AssertionError(
                f"docs job {job_id} reached {observed_status!r}, expected "
                f"{status!r}: {observed['body']}"
            )
        return observed_status == status

    # #5049 rule 1: the poll's own deadline is a wall-clock budget, so its
    # expiry is INCONCLUSIVE and names the budget — never the AssertionError
    # (`docs job <id> not <status>`) this used to raise.
    require_within(
        _reached, timeout_s=budget,
        what=f"docs job {job_id} reached status {status!r}",
    )
    return observed["body"]


def test_poll_until_is_inconclusive_on_a_bound_refusal():
    """#5049: the docs poll's bound refusal is a non-answer — never a FAIL."""

    class _Refusing:
        status_code = 504

        def __init__(self) -> None:
            from tortoise import mcp_auth

            self._message = mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE
            self.text = json.dumps({"detail": self._message})

        def get(self, *_args, **_kwargs):
            return self

        def json(self):
            return {"detail": self._message}

    with pytest.raises(pytest.skip.Exception) as excinfo:
        _poll_until(_Refusing(), "job-1", "completed")
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert f"{transport_wait_bound_s():g}" in message


def test_poll_until_deadline_is_inconclusive_never_an_assertion():
    """#8579 P2-2: the docs poll's OWN deadline must not produce FAIL.

    Deterministic: a 200 whose body never reaches the target status, with the
    budget spent. Pre-fix this raised
    `AssertionError: docs job job-1 not completed: {'status': 'running'}`; the
    rule-1 budget expiry must SKIP and name the budget it spent.
    """

    class _Stuck:
        status_code = 200

        def __init__(self) -> None:
            self.text = '{"status": "running"}'

        def get(self, *_args, **_kwargs):
            return self

        def json(self):
            return {"status": "running"}

    with pytest.raises(pytest.skip.Exception) as excinfo:
        _poll_until(_Stuck(), "job-1", "completed", timeout_s=0.0)
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "0s" in message, message
    assert "docs job job-1 reached status 'completed'" in message, message


def test_poll_until_terminal_mismatch_is_a_fail_not_a_skip():
    """#8590 review P2 must-fail leg: a CONTRADICTORY terminal status is a
    determinate observation, never a machine-load SKIP.

    Deterministic: an answered 200 whose body has already reached the OTHER
    terminal status, with the budget spent. Pre-fix the predicate was false
    forever and the budget exited as `INCONCLUSIVE [#5049]`, dropping the run's
    own failure text; an answered terminal contradiction must FAIL.
    """

    class _Failed:
        status_code = 200
        text = '{"status": "failed", "error": "boom"}'

        def get(self, *_args, **_kwargs):
            return self

        def json(self):
            return {"status": "failed", "error": "boom"}

    try:
        _poll_until(_Failed(), "job-1", "completed", timeout_s=0.0)
    except AssertionError as exc:
        message = str(exc)
    except pytest.skip.Exception as exc:
        raise AssertionError(
            "a contradictory terminal status ('failed' while awaiting "
            f"'completed') was swallowed as an INCONCLUSIVE skip: {exc}"
        ) from exc
    else:
        raise AssertionError(
            "the poll raised no verdict for a contradictory terminal status")
    assert "reached 'failed', expected 'completed'" in message, message
    assert "boom" in message, message


def test_pump_until_midwalk_deadline_is_inconclusive_never_an_assertion():
    """#8579 review P2: the pump-and-observe loop's OWN budget must SKIP, not
    FAIL. Deterministic: a 200 whose body never reaches the mid-walk window,
    with the budget already spent. Pre-fix the loop exited its deadline into
    `assert mid["seen"]` — this pins the conversion through `require_within`.
    """

    class _AnsweredButNeverMidwalk:
        status_code = 200
        text = '{"repos_processed": 0, "progress": 0}'

        def get(self, *_args, **_kwargs):
            return self

        def json(self):
            return {"repos_processed": 0, "progress": 0}

    mid: dict = {"seen": False}
    with pytest.raises(pytest.skip.Exception) as excinfo:
        _pump_until_midwalk(_AnsweredButNeverMidwalk(), "job-1", mid,
                            timeout_s=0.0)
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "0s" in message, message
    assert "mid-walk live progress" in message, message


def test_pump_until_midwalk_answered_error_is_a_fail_not_a_skip():
    """#8590 review P2 must-fail leg: a genuine ANSWERED error on the docs pump
    GET reaches the caller's own assertion — never a machine-load SKIP.

    Pre-fix (no status assertion after `require_answered`) the 404 missed the
    mid-walk window on every iteration and the budget exited as
    `INCONCLUSIVE [#5049]`; the conversion must leave it a FAIL.
    """

    class _NotFound:
        status_code = 404
        text = '{"detail": "job not found"}'

        def get(self, *_args, **_kwargs):
            return self

        def json(self):
            return {"detail": "job not found"}

    mid: dict = {"seen": False}
    try:
        _pump_until_midwalk(_NotFound(), "job-1", mid, timeout_s=0.0)
    except AssertionError:
        return  # expected: the answered 404 reaches the caller's assertion
    except pytest.skip.Exception as exc:
        raise AssertionError(
            "an answered 404 was swallowed as an INCONCLUSIVE skip instead of "
            f"failing: {exc}"
        ) from exc
    raise AssertionError(
        "the pump helper returned without asserting the answered 404 status")


# ── state-key registration ───────────────────────────────────────

def test_github_docs_indexed_state_key_registered():
    """github_docs_indexed must be registered in BOTH live default-state
    dicts + _ALLOWED_STATE_KEYS + the PATCH model — an unregistered key is
    silently dropped by _update_onboarding_state (cycle-3 P1-2)."""
    import tortoise.hosted_api as ha
    assert "github_docs_indexed" in _ONBOARDING_DEFAULT_STATE
    assert "github_docs_indexed" in _ALLOWED_STATE_KEYS
    assert "github_docs_indexed" in ha.DEFAULT_ONBOARDING_STATE
    assert "github_docs_indexed" in ha.OnboardingStatePatchRequest.model_fields
    # #1894: the docs last-indexed timestamp rides the same registration
    # table (allowlist-filtered like every state key).
    assert "github_docs_indexed_at" in _ONBOARDING_DEFAULT_STATE
    assert "github_docs_indexed_at" in _ALLOWED_STATE_KEYS
    assert "github_docs_indexed_at" in ha.DEFAULT_ONBOARDING_STATE
    assert "github_docs_indexed_at" in ha.OnboardingStatePatchRequest.model_fields


def test_github_docs_indexed_round_trip(client, provisioned):
    """The key round-trips through the PATCH surface (allowlist filter must
    not drop it) and flips True after a successful docs job."""
    r = client.tc.patch("/v1/onboarding/state",
                        json={"github_docs_indexed": True})
    assert r.status_code == 200
    assert r.json()["onboarding"]["github_docs_indexed"] is True
    # and through the defaults when unset
    r = client.tc.get("/v1/onboarding/state")
    assert "github_docs_indexed" in r.json()["onboarding"]


# ── job poll + ingestion ─────────────────────────────────────────

def test_docs_job_poll_completed(provisioned, mock_github, ingest_base):
    """POST /v1/index/docs → job poll → completed with honest counts: the
    staged docs are ingested by the deterministic corpus pipeline (Sources
    only — no claim extraction). Repos resolve via the Contents-API mock
    (both repos serve the same docs tree)."""
    r = provisioned.tc.post("/v1/index/docs", json={"org": "acme"})
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    body = _poll_until(provisioned.tc, job_id, "completed")
    assert body["documents_indexed"] == 4  # 2 md files × 2 resolved repos
    assert body["blobs_fetched"] == 4
    assert body["repos_processed"] == 2
    assert body["repos_total"] == 2
    state = provisioned.tc.get("/v1/onboarding/state").json()["onboarding"]
    assert state["github_docs_indexed"] is True
    # #1894: completion stamps the last-indexed timestamp. Strict ISO parse
    # (fromisoformat rejects malformed strings, not just epoch floats).
    assert state["github_docs_indexed_at"], "github_docs_indexed_at must be stamped on completion"
    datetime.fromisoformat(state["github_docs_indexed_at"])  # ISO format
    assert _docs_count(provisioned) == 4


def test_docs_live_progress_written_during_walk(provisioned, mock_github,
                                                ingest_base, monkeypatch):
    """#1894: the docs job poll surfaces LIVE per-repo progress mid-walk —
    a placement regression in the SINGLE-BRANCH (default walk) increment
    site must fail the suite (terminal-only coverage would miss it; the
    all-branches increment site is pinned by
    test_docs_live_progress_all_branches_site). Pump-aware: portal runs
    background tasks only while servicing a request; the hold is a
    loop-friendly asyncio.sleep, never a barrier."""
    import asyncio as _asyncio

    orig_walk = GitHubDocsIndexer.walk_repo

    async def _slow_repo2(self, org_id, repo, *, branch="main"):
        if repo.endswith("/repo2"):
            await _asyncio.sleep(1.0)  # loop-friendly hold on the 2nd repo
        return await orig_walk(self, org_id, repo, branch=branch)

    monkeypatch.setattr(GitHubDocsIndexer, "walk_repo", _slow_repo2)
    r = provisioned.tc.post("/v1/index/docs", json={"org": "acme"})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]

    # Pump + observe via the PUBLIC poll endpoint (the dashboard's surface) —
    # the portal advances the walk while servicing the GET.
    mid = {"seen": False, "repos_processed": 0, "progress": 0,
           "repos_total": 0}
    # #5049: the poll route is not exempt from the transport wait bound — a
    # refusal is the product refusing legibly, not an answer. This loop is a
    # separate pump-and-observe path from `_poll_until`, so BOTH its GET and
    # its own wall-clock deadline are converted (#8579 review P2) — a bound
    # refusal or a load event never exits into a rule-1 FAIL.
    _pump_until_midwalk(provisioned.tc, job_id, mid)

    assert mid["repos_processed"] == 1
    assert mid["repos_total"] == 2
    assert mid["progress"] == 50  # 1 of 2 repos

    body = _poll_until(provisioned.tc, job_id, "completed")
    assert body["repos_processed"] == 2
    assert body["repos_total"] == 2


def test_docs_live_progress_all_branches_site(provisioned, mock_github,
                                              ingest_base, monkeypatch):
    """#1894: the docs 'all branches' increment site (scope_branch == 'all')
    also writes LIVE per-repo progress — a placement regression in THAT site
    must fail the suite. Two repos scoped branch='all' so the first repo's
    increment lands mid-walk (progress 50) before the second repo's slow
    branch walk completes. Pump-aware (portal advances while servicing the
    poll GET)."""
    import asyncio as _asyncio

    entries_main, blobs_main = _mk_files("docs/README.md")
    entries_dev, blobs_dev = _mk_files("docs/DEV.md")
    mock_github.trees["acme/repo1"] = {
        "main": {"sha": "tree-main", "entries": entries_main},
        "dev": {"sha": "tree-dev", "entries": entries_dev},
    }
    mock_github.trees["acme/repo2"] = {
        "main": {"sha": "tree2-main", "entries": entries_main},
        "dev": {"sha": "tree2-dev", "entries": entries_dev},
    }
    mock_github.blobs.update(blobs_main)
    mock_github.blobs.update(blobs_dev)

    orig_walk = GitHubDocsIndexer.walk_repo

    async def _slow_repo2(self, org_id, repo, *, branch="main"):
        if repo.endswith("/repo2"):
            await _asyncio.sleep(1.0)  # loop-friendly hold on the 2nd repo
        return await orig_walk(self, org_id, repo, branch=branch)

    monkeypatch.setattr(GitHubDocsIndexer, "walk_repo", _slow_repo2)
    r = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme",
        "repos": [{"repo": "repo1", "branch": "all"},
                   {"repo": "repo2", "branch": "all"}]})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]

    mid = {"seen": False, "repos_processed": 0, "progress": 0,
           "repos_total": 0}
    # #5049: a bound refusal on the poll is a non-answer (see the
    # single-branch site above); the loop's own deadline is likewise
    # INCONCLUSIVE, never a rule-1 FAIL (#8579 review P2).
    _pump_until_midwalk(provisioned.tc, job_id, mid)

    assert mid["repos_processed"] == 1  # repo1 fully walked (both branches)
    assert mid["repos_total"] == 2
    assert mid["progress"] == 50

    body = _poll_until(provisioned.tc, job_id, "completed")
    assert body["status"] == "completed"
    assert body["repos_processed"] == 2
    assert _docs_count(provisioned) == 4  # 2 files x 2 repos (branch-qualified)


def test_docs_job_single_repo_and_unchanged_rerun_zero_new(
        provisioned, mock_github, ingest_base):
    """Explicit repo scope; an unchanged re-run ingests 0 NEW documents
    (falsification (f) at the job level)."""
    r = provisioned.tc.post("/v1/index/docs",
                            json={"org": "acme", "repo": "repo1"})
    body = _poll_until(provisioned.tc, r.json()["job_id"], "completed")
    assert body["documents_indexed"] == 2
    assert _docs_count(provisioned) == 2

    r2 = provisioned.tc.post("/v1/index/docs",
                             json={"org": "acme", "repo": "repo1"})
    body2 = _poll_until(provisioned.tc, r2.json()["job_id"], "completed")
    assert body2["blobs_fetched"] == 0  # tree-by-sha short-circuit
    assert body2["documents_indexed"] == 0
    assert body2["documents_skipped"] == 2  # unchanged re-run skips both files
    assert _docs_count(provisioned) == 2, \
        "unchanged re-ingest must add 0 new Document nodes (falsification (f))"


def test_docs_job_requires_github_connection(client, ingest_base):
    r = client.tc.post("/v1/index/docs", json={"org": "acme"})
    assert r.status_code == 400
    assert "GitHub not connected" in r.json()["detail"]


def test_docs_job_unresolvable_org_fails(provisioned, ingest_base,
                                         monkeypatch):
    """An org whose repo resolution 404s (org not found / no access) fails
    the job honestly — 0 documents indexed, 0 graph writes, no
    github_docs_indexed state flip (P2, PR #1792)."""
    transport = MockGitHubDocsTransport(repos=["acme/repo1"],
                                        resolve_404=True)

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    r = provisioned.tc.post("/v1/index/docs", json={"org": "acme"})
    body = _poll_until(provisioned.tc, r.json()["job_id"], "failed")
    assert body["documents_indexed"] == 0
    assert _docs_count(provisioned) == 0
    assert body["error"], "failed job must report a readable error"
    assert "not found or no access" in body["error"]
    state = provisioned.tc.get(
        "/v1/onboarding/state").json()["onboarding"]
    assert not state.get("github_docs_indexed"), \
        "an unresolved org is not progress — the state key must not flip"
    # #1894 parity: a 0-progress failure must NOT stamp the timestamp either
    # (same repos_processed>0 branch as the bool) — no fabricated
    # "Indexed · <time>" for a failed team.
    assert not state.get("github_docs_indexed_at"), \
        "an unresolved org must leave github_docs_indexed_at UNSET (parity " \
        "with the bool — no stamp on zero progress)"


def test_docs_job_token_undecryptable(client, ingest_base):
    """A garbage (non-Fernet) github_token_enc fails the job fast with an
    honest error — no fetches, no writes."""
    _provision(client.db_path, org_id=client.org_id)
    reg_sdk = TortoiseSDK(db_path=client.db_path, namespace="registry")
    reg_sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.github_token_enc=$tok",
        params={"id": client.org_id,
                "tok": "garbage-not-a-fernet-token"})
    reg_sdk.close()
    r = client.tc.post("/v1/index/docs", json={"org": "acme"})
    body = _poll_until(client.tc, r.json()["job_id"], "failed")
    assert "Token undecryptable" in body["error"]
    assert _docs_count(client) == 0


def test_docs_job_midwalk_quota_hit(provisioned, mock_github, ingest_base,
                                    monkeypatch):
    """The per-repo DOCUMENTS gate (Fix 3) bounds the overshoot to ONE
    repo's docs, not the whole org: the 3rd enforce_org_limit call
    (repo2's pre-ingest check) raises → repo1's 2 docs are ingested, repo2's
    are not, quota_hit is reported honestly."""
    import tortoise.quota as quota_mod
    real_enforce = quota_mod.enforce_org_limit
    calls = {"n": 0}

    def _counting_enforce(limits, resource, *, sdk=None):
        calls["n"] += 1
        if calls["n"] == 3:  # preflight=1, repo1 pre-ingest=2, repo2 = 3
            raise QuotaExceededError("documents limit reached (test)")
        return real_enforce(limits, resource, sdk=sdk)

    monkeypatch.setattr(quota_mod, "enforce_org_limit", _counting_enforce)
    r = provisioned.tc.post("/v1/index/docs", json={"org": "acme"})
    body = _poll_until(provisioned.tc, r.json()["job_id"], "completed")
    assert body["quota_hit"] is True
    assert body["documents_indexed"] == 2, \
        "only repo1's docs are ingested — the overshoot is ONE repo, not the org"
    assert _docs_count(provisioned) == 2
    # #1894 parity policy: a quota-PARTIAL run with >=1 repo processed is
    # "made progress" — the bool AND the timestamp both stamp (the docs
    # DOCUMENTS gate runs AFTER the increment, so repo2 IS counted).
    state = provisioned.tc.get("/v1/onboarding/state").json()["onboarding"]
    assert state["github_docs_indexed"] is True
    assert state["github_docs_indexed_at"], \
        "quota-partial runs stamp github_docs_indexed_at (parity with the bool)"


# ── documents gate (derived-constant cap) ────────────────────────

def test_402_at_document_cap_points_gate_would_not_fire(
        client, tmp_path, monkeypatch, ingest_base):
    """The docs job gates on the DOCUMENTS resource — a team over the points
    cap (2 non-episodic points, max_points=1) whose documents count is under
    the derived cap runs fine; at the documents cap the job 402s with the
    documents message (the points gate would NOT have fired — it is vacuous
    for Documents)."""
    _provision(client.db_path, org_id=client.org_id, max_points=1)
    entries, blobs = _mk_files("docs/README.md")
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1"],
        trees=_docs_tree(sha="tree-v1", entries=entries), blobs=blobs)

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    # 2 non-episodic points → OVER the points cap (max_points=1) — the
    # points gate WOULD 402, but the docs job must not use it.
    sdk = _team_sdk(client)
    sdk._create_point("statement", "claim one")
    sdk._create_point("statement", "claim two")
    sdk.close()

    r = client.tc.post("/v1/index/docs", json={"org": "acme"})
    body = _poll_until(client.tc, r.json()["job_id"], "completed")
    assert body["documents_indexed"] == 1, \
        "points gate must NOT fire for docs — the documents gate is the gate"
    assert _docs_count(client) == 1

    # now drive the documents count to the derived cap (max_points=1 →
    # max_documents=10): the next job 402s with the documents message
    _seed_documents(client, 9)
    assert _docs_count(client) == 10
    r2 = client.tc.post("/v1/index/docs", json={"org": "acme"})
    body2 = _poll_until(client.tc, r2.json()["job_id"], "failed")
    assert "documents limit reached" in body2["error"]
    assert body2["documents_indexed"] == 0
    assert _docs_count(client) == 10, "no writes past the cap"


def test_transcript_not_counted_docs_cap(client, tmp_path, monkeypatch,
                                         ingest_base):
    """Session transcripts (documentKind='transcript') do NOT consume the
    docs cap (T2-P2a): 9 brief docs + 1 transcript = 9 counted < 10 → the
    job runs (a session-captured Document never 402s the docs gate)."""
    _provision(client.db_path, org_id=client.org_id, max_points=1)
    _seed_documents(client, 9, kind="brief")
    _seed_documents(client, 1, kind="transcript")
    entries, blobs = _mk_files("docs/README.md")
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1"],
        trees=_docs_tree(sha="tree-v1", entries=entries), blobs=blobs)

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    r = client.tc.post("/v1/index/docs", json={"org": "acme"})
    body = _poll_until(client.tc, r.json()["job_id"], "completed")
    assert body["documents_indexed"] == 1
    # the transcript did not count toward the cap (9 counted, not 10)
    assert _docs_count(client) == 10  # 9 brief + 1 transcript + 1 new


def test_null_kind_source_not_counted(client, tmp_path, monkeypatch,
                                      ingest_base):
    """D10 (ONTOLOGY v3.15 §4.4): only a Source with a non-NULL documentKind
    is a document — a NULL-kind Source is a session/connector/provenance node
    and does NOT consume the docs cap (the discriminator is ``documentKind IS
    NOT NULL AND documentKind <> 'transcript'``, never the COALESCE-to-empty
    form, which would meter ~2,193 never-metered Sources). The docs endpoint's
    own docs always carry a documentKind ('brief' fallback) and DO count, so
    the no-leak property survives."""
    _provision(client.db_path, org_id=client.org_id, max_points=1)
    _seed_documents(client, 10, kind=None)
    # NULL-kind Sources are not documents → the cap counts nothing here.
    assert _docs_count(client) == 0, \
        "NULL-kind Sources must not be metered (D10: documentKind IS NOT NULL)"
    entries, blobs = _mk_files("docs/README.md")
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1"],
        trees=_docs_tree(sha="tree-v1", entries=entries), blobs=blobs)

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    r = client.tc.post("/v1/index/docs", json={"org": "acme"})
    # The 10 NULL-kind Sources do not trip the gate — the job runs.
    body = _poll_until(client.tc, r.json()["job_id"], "completed")
    assert body.get("quota_hit") is False
    assert body["documents_indexed"] == 1
    # The ingested doc Source carries documentKind ('brief' fallback) → it IS
    # a document and IS metered (a frontmatter-less docs-endpoint doc cannot
    # escape the cap).
    assert _docs_count(client) == 1, \
        "an ingested doc Source carries documentKind and IS metered"


# ── fail-closed sandbox ──────────────────────────────────────────

def test_unset_base_fails_closed(client, tmp_path, monkeypatch):
    """TORTOISE_INGEST_BASE_DIR unset ⇒ honest job failure, NO writes
    (fail-closed — the endpoint is tenant-reachable; the ingest_dir_is_safe
    'any absolute path when unset' leniency does not apply here).

    #16026: the job body no longer names the switch — a hosted tenant cannot set
    it, so the name is a server-configuration fact, not a remedy. It carries a
    quotable ``err_<12hex>`` instead, and the switch name (with the operational
    detail) is in the server log beside that same ref.
    """
    _provision(client.db_path, org_id=client.org_id)
    monkeypatch.delenv("TORTOISE_INGEST_BASE_DIR", raising=False)
    entries, blobs = _mk_files("docs/README.md")
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1"],
        trees=_docs_tree(sha="tree-v1", entries=entries), blobs=blobs)

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    r = client.tc.post("/v1/index/docs", json={"org": "acme"})
    body = _poll_until(client.tc, r.json()["job_id"], "failed")
    assert "TORTOISE_INGEST_BASE_DIR" not in body["error"], body
    assert re.search(r"err_[0-9a-zA-Z]+", body["error"]), body
    assert body["documents_indexed"] == 0
    assert _docs_count(client) == 0
    state = client.tc.get("/v1/onboarding/state").json()["onboarding"]
    assert not state.get("github_docs_indexed"), \
        "no writes, no state flip on an unset sandbox"
    # #1894 parity: no progress → no stamp (see the 404-org failure test).
    assert not state.get("github_docs_indexed_at"), \
        "an unset sandbox must leave github_docs_indexed_at UNSET (no stamp " \
        "on zero progress)"


# ── cross-team isolation + kind-scoped single-flight ─────────────

def test_cross_team_job_poll_404(provisioned, mock_github, ingest_base):
    """Team B polling team A's docs job_id ⇒ 404 (team-scoped _INDEX_JOBS
    isolation, T1-P2/P2)."""
    r = provisioned.tc.post("/v1/index/docs", json={"org": "acme"})
    job_id = r.json()["job_id"]
    # simulate team B: same app, different dependency-override identity
    from tortoise.hosted_api import get_current_org
    app.dependency_overrides[get_current_org] = lambda: {
        "org_id": "some-other-team", "tier": "free", "key_id": "k2",
        "legacy_full_access": True,
        "max_users": 1, "max_graphs": 1, "max_teams": 1, "max_points": 10000,
        "max_sessions": None,
    }
    rb = require_answered(
        provisioned.tc.get(f"/v1/index/docs/{job_id}"),
        what=f"GET /v1/index/docs/{job_id} answered (cross-team 404)",
    )
    assert rb.status_code == 404
    # team A still polls fine
    app.dependency_overrides[get_current_org] = lambda: {
        "org_id": provisioned.org_id, "tier": "free", "key_id": "k1",
        "legacy_full_access": True,
        "max_users": 1, "max_graphs": 1, "max_teams": 1, "max_points": 10000,
        "max_sessions": None,
    }
    body = _poll_until(provisioned.tc, job_id, "completed")
    assert body["status"] == "completed"


def test_docs_single_flight_kind_scoped(provisioned, mock_github, ingest_base,
                                        monkeypatch):
    """The docs single-flight is KIND-SCOPED: an in-flight github job does
    NOT block a docs job (different kinds), and a second docs POST reuses
    the in-flight docs job."""
    from tortoise.hosted_api import _start_index_job
    gh_job, gh_new = _start_index_job(provisioned.org_id, kind="github")
    assert gh_new is True
    docs_job, docs_new = _start_index_job(provisioned.org_id, kind="docs")
    assert docs_new is True, "a github in-flight job must not block the docs job"
    assert docs_job != gh_job
    # a second docs POST reuses the in-flight docs job
    docs_job2, docs_new2 = _start_index_job(provisioned.org_id, kind="docs")
    assert docs_new2 is False
    assert docs_job2 == docs_job
    # github-reuse direction: a second github job reuses the in-flight one
    gh_job2, gh_new2 = _start_index_job(provisioned.org_id, kind="github")
    assert gh_new2 is False
    assert gh_job2 == gh_job
    # and the github job is untouched by the docs reuse
    assert gh_job in _INDEX_JOBS
    # mark the directly-created entries terminal so the fixture teardown's
    # _drain_jobs exits immediately instead of spinning the full 5s
    for jid in (gh_job, docs_job):
        if jid in _INDEX_JOBS:
            _INDEX_JOBS[jid]["status"] = "completed"


# ── #1845: multi-repo + per-repo branch scope ────────────────────


def test_docs_job_multi_repo_scope(provisioned, mock_github, ingest_base):
    """#1845: a {repos: [...]} list scopes the walk to EXACTLY those repos
    (each default branch), instead of the org-wide resolve."""
    r = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repos": [{"repo": "repo1"}]})
    assert r.status_code == 200
    body = _poll_until(provisioned.tc, r.json()["job_id"], "completed")
    assert body["repos_processed"] == 1
    assert body["repos_total"] == 1
    assert body["documents_indexed"] == 2  # repo1's 2 md files only
    assert _docs_count(provisioned) == 2


def test_docs_job_invalid_repo_scope_400(provisioned, mock_github,
                                         ingest_base):
    """#1845 (review P1 parity): a malicious repo short name inside the
    scope list must be rejected (400) before reaching the GitHub URL."""
    for bad in ("../victimorg/x", "a/b?q=1", "repo name"):
        r = provisioned.tc.post("/v1/index/docs", json={
            "org": "acme", "repos": [{"repo": bad}]})
        assert r.status_code == 400, f"repo={bad!r} should 400"


def test_docs_job_specific_branch_scope(provisioned, mock_github,
                                        ingest_base):
    """#1845: a repo scope with a SPECIFIC branch walks that branch (the\n    docs mock serves a 'dev' tree for repo1)."""
    entries, blobs = _mk_files("docs/DEV.md")
    mock_github.trees["acme/repo1"]["dev"] = {
        "sha": "tree-dev", "entries": entries}
    mock_github.blobs.update(blobs)
    r = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repos": [{"repo": "repo1", "branch": "dev"}]})
    assert r.status_code == 200
    body = _poll_until(provisioned.tc, r.json()["job_id"], "completed")
    assert body["status"] == "completed"
    assert body["documents_indexed"] == 1  # only docs/DEV.md
    assert _docs_count(provisioned) == 1


def test_docs_job_all_branches_scope(provisioned, mock_github, ingest_base):
    """#1845: branch \"all\" walks EVERY branch of the repo — branch-qualified\n    corpus keeps doc ids BRANCH-UNIQUE (main + dev trees both staged)."""
    entries_main, blobs_main = _mk_files("docs/README.md")
    entries_dev, blobs_dev = _mk_files("docs/DEV.md")
    mock_github.trees["acme/repo1"] = {
        "main": {"sha": "tree-main", "entries": entries_main},
        "dev": {"sha": "tree-dev", "entries": entries_dev},
    }
    mock_github.blobs.update(blobs_main)
    mock_github.blobs.update(blobs_dev)
    r = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repos": [{"repo": "repo1", "branch": "all"}]})
    assert r.status_code == 200
    body = _poll_until(provisioned.tc, r.json()["job_id"], "completed")
    assert body["status"] == "completed"
    # 1 file on main + 1 file on dev — branch-unique doc ids, no collision
    assert body["documents_indexed"] == 2
    assert _docs_count(provisioned) == 2


def test_docs_job_invalid_branch_scope_400(provisioned, mock_github,
                                           ingest_base):
    """#1845 review P1-1: a malicious branch inside a scope must be rejected
    (400) — dot-segment traversal would escape the repo/org boundary via
    httpx URL normalization. Git refs can never contain '..', so the
    rejection is lossless."""
    for bad in ("../../victimorg/git/trees/main", "..", "//", "a b",
                "feature/x/../.."):
        r = provisioned.tc.post("/v1/index/docs", json={
            "org": "acme", "repos": [{"repo": "repo1", "branch": bad}]})
        assert r.status_code == 400, f"branch={bad!r} should 400"


def test_docs_job_default_then_all_no_duplicates(
        provisioned, mock_github, ingest_base):
    """#1845 review P2-2: the default walk and an 'all branches' re-index of
    the SAME repo must NOT duplicate Documents. walk_repo branch-qualifies
    by the RESOLVED branch (always), so the default main walk and the
    'all' main walk share the SAME doc ids (main content under main/), and
    dev content is additive under dev/."""
    entries_main, blobs_main = _mk_files("docs/README.md")
    entries_dev, blobs_dev = _mk_files("docs/DEV.md")
    mock_github.trees["acme/repo1"] = {
        "main": {"sha": "tree-main", "entries": entries_main},
        "dev": {"sha": "tree-dev", "entries": entries_dev},
    }
    mock_github.blobs.update(blobs_main)
    mock_github.blobs.update(blobs_dev)

    # 1) default walk of repo1 (main) — 1 doc
    r1 = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repos": [{"repo": "repo1"}]})
    body1 = _poll_until(provisioned.tc, r1.json()["job_id"], "completed")
    assert body1["documents_indexed"] == 1

    # 2) 'all branches' — main (same doc id, 0 NEW) + dev (1 NEW)
    r2 = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repos": [{"repo": "repo1", "branch": "all"}]})
    body2 = _poll_until(provisioned.tc, r2.json()["job_id"], "completed")
    assert body2["status"] == "completed"
    # main's README is branch-qualified under main/ — SAME doc id as the
    # default walk (which also resolved main), so it dedups; dev adds 1.
    assert body2["documents_indexed"] == 1, \
        "only the new dev doc should index (main dedups)"
    assert _docs_count(provisioned) == 2, \
        "main + dev = 2 unique docs, no duplicates from the re-index"


def test_docs_job_empty_branch_means_default(provisioned, mock_github,
                                             ingest_base):
    """#1845 (review): a scope with branch '' (the client's default
    contract) is the DEFAULT walk — not a 400 and not a scoped junk branch."""
    r = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repos": [{"repo": "repo1", "branch": ""}]})
    assert r.status_code == 200
    body = _poll_until(provisioned.tc, r.json()["job_id"], "completed")
    assert body["status"] == "completed"
    assert body["documents_indexed"] == 2  # repo1's main tree (default walk)


def test_docs_job_non_string_branch_400(provisioned, mock_github,
                                        ingest_base):
    """#1845 (review): a non-string branch (e.g. a number) must 400, never
    500 — the branch value reaches a GitHub URL path and must be typed."""
    r = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repos": [{"repo": "repo1", "branch": 5}]})
    assert r.status_code == 400, "non-string branch should 400, not 500"


def test_legacy_unqualified_corpus_cleaned(provisioned, mock_github,
                                           ingest_base):
    """#1845 review (deep bug scan): a pre-#1845 UNQUALIFIED corpus
    ({owner}/{repo}/docs/... + .manifest/{owner}/{name}.json) is removed on
    the first new-layout walk — it would otherwise be ingested under the new
    branch-qualified tree, duplicating every doc (same content, two ids)."""
    from tortoise.indexer.github_docs import GitHubDocsIndexer
    org_root = GitHubDocsIndexer.org_root(provisioned.org_id)
    legacy_docs = org_root / "acme" / "repo1" / "docs"
    legacy_docs.mkdir(parents=True, exist_ok=True)
    (legacy_docs / "README.md").write_text("# legacy\n")
    legacy_manifest = org_root / ".manifest" / "acme" / "repo1.json"
    legacy_manifest.parent.mkdir(parents=True, exist_ok=True)
    legacy_manifest.write_text('{"tree_sha":"legacy","branch":"main"}')

    r = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repos": [{"repo": "repo1"}]})
    body = _poll_until(provisioned.tc, r.json()["job_id"], "completed")
    assert body["status"] == "completed"
    assert not legacy_docs.exists(), \
        "the legacy unqualified docs/ dir must be removed"
    assert not legacy_manifest.exists(), \
        "the legacy unqualified manifest must be removed"


def test_docs_job_extracts_curated_scopes_incrementally_under_budget(
        provisioned, ingest_base, monkeypatch):
    """#16034: hosted /v1/index/docs wires curated path_scopes + incremental,
    quota-bounded extractor_v2 document extraction end-to-end.

    Zero-budget staging stays Sources-only (0 LLM) without failing; an opt-in
    curated scope list extracts the changed docs through the token-metered v2
    mock into live, searchable Points with corpus:// extractedFrom provenance
    and records capture token spend; unchanged rerun costs 0 LLM/0 spend; a
    changed blob under an exhausted budget stays pending with 0 over-budget
    graph writes and extracts cleanly once the budget is raised; another org
    cannot consume this org's allowance or see its claims.
    """
    import tortoise.metering as metering_mod
    import tortoise.sdk as sdk_mod
    from tortoise.hosted_api import get_current_org
    from tortoise.sdk import _V2SessionMock as _OrigV2Mock

    files = {
        "docs/guide.md": (
            "# Docs Guide\n"
            "Enterprise teams require annual seat pricing with SSO included.\n"
        ),
        "README.md": (
            "# Readme\n"
            "Platform Team owns the billing strategy for every plan.\n"
        ),
        "adr/0001.md": (
            "---\n"
            "title: ADR 0001 Pricing Decision\n"
            "type: decisionDoc\n"
            "---\n"
            "# ADR 0001\n"
            "We decided to use predictable seat pricing for all enterprise plans.\n"
        ),
        "handoffs/ops.md": (
            "# Handoff Ops\n"
            "On-call runbooks cover the billing strategy rollout.\n"
        ),
        "src/other.md": (
            "# Source Other\n"
            "This file must never be indexed or extracted.\n"
        ),
    }
    entries = []
    blobs: dict[str, bytes] = {}
    shas: dict[str, str] = {}
    for path, body in files.items():
        data = body.encode("utf-8")
        entry = gh_docs_entry(path, data=data)
        entries.append(entry)
        blobs[entry["sha"]] = data
        shas[path] = entry["sha"]
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1"],
        trees={"acme/repo1": {"main": {"sha": "tree-v1", "entries": entries}}},
        blobs=blobs)

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", raising=False)

    model_state = {"calls": 0, "burn": False}

    class _TokenDocModel(_OrigV2Mock):
        def __init__(self):
            super().__init__()
            self.last_prompt_tokens = 1
            self.last_completion_tokens = 1
            self.last_cost_usd = 0.0
            self.provider = "mock"
            self.route = "mock"
            self.failover_used = False

        def complete(self, *, system, user, max_tokens=None):
            model_state["calls"] += 1
            text = super().complete(
                system=system, user=user, max_tokens=max_tokens)
            if model_state["burn"]:
                self.last_prompt_tokens = 100_000
                self.last_completion_tokens = 100_000
            else:
                self.last_prompt_tokens = max(1, len(system) + len(user))
                self.last_completion_tokens = max(1, len(text) // 4)
            self.last_cost_usd = 0.0
            return text

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _TokenDocModel)

    spend = {"calls": 0, "tokens_in": 0, "tokens_out": 0}
    real_record = metering_mod.record_capture_usage

    def _recording_usage(*args, **kwargs):
        spend["calls"] += 1
        spend["tokens_in"] += int(kwargs.get("tokens_in") or 0)
        spend["tokens_out"] += int(kwargs.get("tokens_out") or 0)
        return real_record(*args, **kwargs)

    monkeypatch.setattr(
        metering_mod, "record_capture_usage", _recording_usage)

    org_id = provisioned.org_id

    # 1. Zero-budget fail-closed: stages docs/guide.md, extracts 0, 0 LLM calls.
    r = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repo": "repo1"})
    assert r.status_code == 200, r.text
    body = _poll_until(provisioned.tc, r.json()["job_id"], "completed")
    assert body["documents_indexed"] == 1, body
    assert body["documents_extracted"] == 0, body
    assert body["documents_pending"] >= 1, body
    assert model_state["calls"] == 0, "zero allowance must make 0 LLM calls"
    sdk_zero = _team_sdk(provisioned)
    try:
        from tortoise.file_indexer import derive_document_id
        org_root = GitHubDocsIndexer.org_root(org_id)
        guide_doc_id = derive_document_id(
            org_root / "acme" / "repo1" / "main" / "docs" / "guide.md",
            org_root)
        guide_state = sdk_zero._get_proj().g.ro_query(
            "MATCH (s:Source) WHERE s.id = $did OR s.url = $did "
            "RETURN s.needs_extraction",
            params={"did": guide_doc_id}).result_set
        assert guide_state and guide_state[0][0] is True, guide_state
    finally:
        sdk_zero.close()

    # 2. Invalid scope is refused; funded curated scopes extract 4 docs only.
    bad = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repo": "repo1", "path_scopes": ["src"]})
    assert bad.status_code == 400, bad.text

    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", json.dumps({org_id: 1_000_000}))
    curated = ["docs", "readme", "adr", "handoffs"]
    r2 = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repo": "repo1", "path_scopes": curated})
    assert r2.status_code == 200, r2.text
    body2 = _poll_until(provisioned.tc, r2.json()["job_id"], "completed")
    assert body2["documents_extracted"] == 4, body2
    assert body2["extraction_failures"] == 0, body2
    assert body2["documents_pending"] == 0, body2
    assert _docs_count(provisioned) == 4
    assert model_state["calls"] > 0
    assert not any(shas["src/other.md"] in str(req.url)
                   for req in transport.requests), \
        "src/other.md must never be fetched under curated scopes"

    sdk_a = _team_sdk(provisioned)
    try:
        point_rows = sdk_a._get_proj().g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
            "WHERE s.url STARTS WITH 'corpus://' "
            "RETURN p.id, p.status, s.url, p.content").result_set
        assert len(point_rows) >= 4, point_rows
        assert all(row[1] == "live" for row in point_rows), point_rows
        urls = {row[2] for row in point_rows}
        for rel in ("docs/guide.md", "README.md", "adr/0001.md",
                    "handoffs/ops.md"):
            assert any(url.endswith(rel) for url in urls), (rel, urls)
        assert not any("must never be indexed" in str(row) for row in point_rows)
        from tortoise.file_indexer import derive_document_id
        org_root = GitHubDocsIndexer.org_root(org_id)
        adr_doc_id_check = derive_document_id(
            org_root / "acme" / "repo1" / "main" / "adr" / "0001.md",
            org_root)
        adr_meta = sdk_a._get_proj().g.ro_query(
            "MATCH (s:Source) WHERE s.id = $did OR s.url = $did "
            "RETURN s.title, s.documentKind, s.sourceKind",
            params={"did": adr_doc_id_check}).result_set
        assert adr_meta and adr_meta[0][0] == "ADR 0001 Pricing Decision", adr_meta
        assert adr_meta and adr_meta[0][1] == "decisionDoc", adr_meta
        # #16034 review P3: sourceKind is the type axis ('document'); the
        # genre (documentKind) never leaks onto it.
        assert adr_meta and adr_meta[0][2] == "document", adr_meta
        hits = sdk_a.search_knowledge(
            query="annual seat pricing", entity_type="point")
        hit_rows = hits.get("results", hits) if isinstance(hits, dict) else hits
        hit_ids = {row.get("id") for row in hit_rows if isinstance(row, dict)}
        assert hit_ids & {row[0] for row in point_rows}, (hit_ids, point_rows)
    finally:
        sdk_a.close()
    assert spend["calls"] > 0 and spend["tokens_in"] > 0
    usage = metering_mod.get_capture_usage(org_id)
    assert usage["measured"] is True and usage["capture_tokens_total"] > 0, usage

    # 3. Identical unchanged rerun: 0 LLM calls, 0 additional spend.
    calls_before = model_state["calls"]
    spend_before = dict(spend)
    usage_before = usage["capture_tokens_total"]
    r3 = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repo": "repo1", "path_scopes": curated})
    body3 = _poll_until(provisioned.tc, r3.json()["job_id"], "completed")
    assert body3["documents_extracted"] == 0, body3
    assert body3["documents_pending"] == 0, body3
    assert model_state["calls"] == calls_before
    assert spend == spend_before
    assert metering_mod.get_capture_usage(org_id)["capture_tokens_total"] == \
        usage_before

    # 4. Changed blob + exhausted budget leaves the doc pending with 0 writes.
    new_adr = (
        b"# ADR 0001\n"
        b"Amended: annual seat pricing includes audit logs for enterprise teams.\n"
    )
    new_entry = gh_docs_entry("adr/0001.md", data=new_adr)
    entries = [new_entry if e["path"] == "adr/0001.md" else e for e in entries]
    blobs[new_entry["sha"]] = new_adr
    transport.blobs[new_entry["sha"]] = new_adr
    transport.trees["acme/repo1"]["main"] = {
        "sha": "tree-v2", "entries": entries}

    used = metering_mod.get_capture_usage(org_id)["capture_tokens_total"]
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: used + 150_000}))
    model_state["burn"] = True
    sdk_a = _team_sdk(provisioned)
    try:
        points_before = sdk_a._get_proj().g.ro_query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
    finally:
        sdk_a.close()
    r4 = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repo": "repo1", "path_scopes": curated})
    body4 = _poll_until(provisioned.tc, r4.json()["job_id"], "completed")
    assert model_state["calls"] > calls_before, (
        "burn call should run inside remaining budget before post-call gate")
    assert body4["documents_extracted"] == 0, body4
    assert body4["documents_pending"] >= 1, body4
    sdk_a = _team_sdk(provisioned)
    try:
        points_after_burn = sdk_a._get_proj().g.ro_query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
        assert points_after_burn == points_before, (
            "exhausted budget must make 0 over-budget graph writes")
        from tortoise.file_indexer import derive_document_id
        org_root = GitHubDocsIndexer.org_root(org_id)
        adr_doc_id = derive_document_id(
            org_root / "acme" / "repo1" / "main" / "adr" / "0001.md",
            org_root)
        adr_state = sdk_a._get_proj().g.ro_query(
            "MATCH (s:Source) WHERE s.id = $did OR s.url = $did "
            "RETURN s.needs_extraction",
            params={"did": adr_doc_id}).result_set
        assert adr_state and adr_state[0][0] is True, adr_state
    finally:
        sdk_a.close()

    # Raise the budget: only the pending changed file extracts cleanly.
    model_state["burn"] = False
    used_after_burn = metering_mod.get_capture_usage(
        org_id)["capture_tokens_total"]
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({org_id: used_after_burn + 1_000_000}))
    calls_before_retry = model_state["calls"]
    r5 = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repo": "repo1", "path_scopes": curated})
    body5 = _poll_until(provisioned.tc, r5.json()["job_id"], "completed")
    assert body5["documents_extracted"] == 1, body5
    assert body5["documents_pending"] == 0, body5
    assert model_state["calls"] > calls_before_retry
    sdk_a = _team_sdk(provisioned)
    try:
        adr_state = sdk_a._get_proj().g.ro_query(
            "MATCH (s:Source) WHERE s.id = $did OR s.url = $did "
            "RETURN s.needs_extraction",
            params={"did": adr_doc_id}).result_set
        assert adr_state and adr_state[0][0] is False, adr_state
        hits = sdk_a.search_knowledge(
            query="audit logs annual seat pricing", entity_type="point")
        hit_rows = hits.get("results", hits) if isinstance(hits, dict) else hits
        texts = {str(row.get("content") or "") for row in hit_rows
                 if isinstance(row, dict)}
        assert any("audit logs" in t for t in texts), texts
    finally:
        sdk_a.close()

    # 5. Tenant isolation: Org B (0 grant) spends nothing and sees no Org A claims.
    org_b = f"test-docs-other-{os.urandom(4).hex()}"
    _provision(provisioned.db_path, org_id=org_b)
    orig_override = app.dependency_overrides[get_current_org]
    base_org = orig_override()
    org_b_org = {**base_org, "org_id": org_b}
    app.dependency_overrides[get_current_org] = lambda: org_b_org
    try:
        calls_before_b = model_state["calls"]
        rb = provisioned.tc.post("/v1/index/docs", json={
            "org": "acme", "repo": "repo1", "path_scopes": curated})
        assert rb.status_code == 200, rb.text
        body_b = _poll_until(provisioned.tc, rb.json()["job_id"], "completed")
        assert body_b["documents_extracted"] == 0, body_b
        assert body_b["documents_pending"] >= 1, body_b
        assert model_state["calls"] == calls_before_b
        from tortoise.document_budget import remaining_document_tokens
        from tortoise.quota import resolve_org_limits
        assert remaining_document_tokens(org_b, resolve_org_limits(org_b)) == 0
        assert remaining_document_tokens(org_id, resolve_org_limits(org_id)) > 0
        # #16034 review P3: an explicit None token cap stays fail-closed (0),
        # never a silent unlimited document-extraction job.
        assert remaining_document_tokens(
            org_id, {"max_extraction_tokens": None}) == 0
        sdk_b = TortoiseSDK(db_path=provisioned.db_path, namespace=org_b)
        try:
            b_points = sdk_b._get_proj().g.ro_query(
                "MATCH (p:Point) RETURN count(p)").result_set[0][0]
            assert b_points == 0, "Org B must not see Org A's extracted claims"
        finally:
            sdk_b.close()
    finally:
        app.dependency_overrides[get_current_org] = orig_override


def test_docs_job_selection_conflict_is_retryable_not_reused(
        provisioned, mock_github, monkeypatch):
    """#16034 review P2-1: the docs single-flight reuses IDENTICAL work only.

    Recorded decision (#16034 comment 7689564549): *"Reuse identical work. If
    a different selection is in flight, let the current job finish and make
    the new choice visibly pending or retryable. Never report the first job
    as success for the second, or start two concurrent walks."*

    An identical selection (absent path_scopes == explicit ["docs"]) reuses
    the live job; a request whose repos or path_scopes DIFFER is refused
    with 409 + Retry-After — never answered with the in-flight job's id —
    and the job entry stamps the selection it actually runs so the status
    readback names it.
    """
    import asyncio
    import threading

    import tortoise.hosted_api as ha

    release = threading.Event()

    async def _hold_run(job_id, org_id, gh_org, scopes, *,
                        path_scopes=None):
        await asyncio.to_thread(release.wait, 10)

    monkeypatch.setattr(ha, "_run_docs_indexing", _hold_run)
    job1 = None
    try:
        r1 = provisioned.tc.post("/v1/index/docs", json={"org": "acme"})
        assert r1.status_code == 200, r1.text
        job1 = r1.json()["job_id"]

        # identical selection (absent == explicit ["docs"]) reuses the job
        r_same = provisioned.tc.post("/v1/index/docs", json={
            "org": "acme", "path_scopes": ["docs"]})
        assert r_same.status_code == 200, r_same.text
        assert r_same.json()["job_id"] == job1

        # a DIFFERENT path selection is visibly retryable, not reused
        r_diff = provisioned.tc.post("/v1/index/docs", json={
            "org": "acme", "path_scopes": ["docs", "readme"]})
        assert r_diff.status_code == 409, r_diff.text
        assert job1 in r_diff.json().get("detail", ""), r_diff.json()
        assert r_diff.headers.get("retry-after")

        # a DIFFERENT repo scope is refused the same way
        r_repos = provisioned.tc.post("/v1/index/docs", json={
            "org": "acme", "repos": [{"repo": "repo2"}]})
        assert r_repos.status_code == 409, r_repos.text
        assert job1 in r_repos.json().get("detail", ""), r_repos.json()

        # exactly ONE docs job was minted (no second concurrent walk)
        docs_jobs = [j for j in ha._INDEX_JOBS.values()
                     if j.get("org_id") == provisioned.org_id
                     and j.get("kind") == "docs"]
        assert len(docs_jobs) == 1, docs_jobs

        # the status readback names the selection the live job actually runs
        status = provisioned.tc.get(f"/v1/index/docs/{job1}")
        assert status.status_code == 200, status.text
        body = status.json()
        assert body["path_scopes"] == ["docs"], body
        assert body["scopes"] is None, body
        assert body["status"] == "started", body
    finally:
        release.set()
        if job1 is not None and job1 in ha._INDEX_JOBS:
            ha._INDEX_JOBS[job1]["status"] = "completed"


def test_docs_job_provider_error_counts_failure_and_continues(
        provisioned, ingest_base, monkeypatch, caplog):
    """#16034 review P2: per-document size/provider errors do not abort the
    job as metering failures.

    One staged document exceeds ``MAX_INGEST_TEXT_BYTES`` (100 KB, below
    ``MAX_DOCS_BLOB_BYTES = 1 MiB``) and raises a size refusal before any
    write, a second document's model call raises ``RuntimeError("upstream
    503")``, and a third valid document follows them. The job must finish
    ``completed`` with ``extraction_failures == 2``, the upstream error in
    ``errors``, both failing documents pending, and the third document still
    extracted (not mass-stranded with ``"usage unavailable"``).
    """
    import tortoise.sdk as sdk_mod
    from tortoise.sdk import _V2SessionMock as _OrigV2Mock

    files = {
        "docs/00-oversize.md": "# Oversize\n" + ("word " * 25_000),
        "docs/a-bad.md": (
            "# Bad\nBOOM marker so the model call for this file fails.\n"
        ),
        "docs/b-good.md": (
            "# Good\n"
            "Enterprise teams require annual seat pricing with SSO included.\n"
        ),
    }
    entries = []
    blobs: dict[str, bytes] = {}
    for path, body in files.items():
        data = body.encode("utf-8")
        entry = gh_docs_entry(path, data=data)
        entries.append(entry)
        blobs[entry["sha"]] = data
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1"],
        trees={"acme/repo1": {"main": {"sha": "tree-err", "entries": entries}}},
        blobs=blobs)

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({provisioned.org_id: 1_000_000}))

    class _BoomOnMarkerModel(_OrigV2Mock):
        def __init__(self):
            super().__init__()
            self.last_prompt_tokens = 1
            self.last_completion_tokens = 1
            self.last_cost_usd = 0.0
            self.provider = "mock"
            self.route = "mock"
            self.failover_used = False

        def complete(self, *, system, user, max_tokens=None):
            if "BOOM" in (user or ""):
                raise RuntimeError("upstream 503")
            text = super().complete(
                system=system, user=user, max_tokens=max_tokens)
            self.last_prompt_tokens = max(1, len(system) + len(user))
            self.last_completion_tokens = max(1, len(text) // 4)
            self.last_cost_usd = 0.0
            return text

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _BoomOnMarkerModel)

    with caplog.at_level("WARNING"):
        r = provisioned.tc.post("/v1/index/docs", json={
            "org": "acme", "repo": "repo1"})
        assert r.status_code == 200, r.text
        body = _poll_until(provisioned.tc, r.json()["job_id"], "completed")
    assert body["status"] == "completed", body
    assert body["documents_extracted"] == 1, body
    assert body["extraction_failures"] == 2, body
    assert body["documents_pending"] >= 2, body
    joined = " ".join(str(e) for e in body["errors"])
    assert "Document extraction failed" in joined, body["errors"]
    assert "err_" in joined, body["errors"]
    assert "upstream 503" not in joined, body["errors"]
    assert "RuntimeError" not in joined, body["errors"]
    assert "usage unavailable" not in joined, body["errors"]
    assert "upstream 503" in caplog.text, caplog.text
    sdk_err = _team_sdk(provisioned)
    try:
        from tortoise.file_indexer import derive_document_id
        org_root = GitHubDocsIndexer.org_root(provisioned.org_id)
        oversize_did = derive_document_id(
            org_root / "acme" / "repo1" / "main" / "docs" / "00-oversize.md",
            org_root,
        )
        oversize_state = sdk_err._get_proj().g.ro_query(
            "MATCH (s:Source) WHERE s.id = $did OR s.url = $did "
            "RETURN s.needs_extraction",
            params={"did": oversize_did},
        ).result_set
        assert oversize_state and oversize_state[0][0] is True, oversize_state
    finally:
        sdk_err.close()


def test_document_budget_malformed_usage_fails_closed(tmp_path, monkeypatch):
    """#16034 review P2/P3: raising token counts mark ``DocumentBudget``
    ``unmeasured``, block partial multi-piece graph writes, and report usage
    unavailability instead of budget exhaustion when ``errors`` is empty."""
    from tortoise.document_budget import DocumentBudget
    from tortoise.sdk import _V2SessionMock

    class _RawUsageModel:
        def __init__(self, prompt_tok, completion_tok):
            self.last_prompt_tokens = prompt_tok
            self.last_completion_tokens = completion_tok

        def complete(self, *, system, user, max_tokens=None):
            return '{"points": [], "entities": [], "events": [], "operators": []}'

    usage_calls: list[tuple[int, int]] = []
    nan_budget = DocumentBudget(
        _RawUsageModel(float("nan"), 1), 10_000,
        on_usage=lambda _m, p, c: usage_calls.append((p, c)),
    )
    with pytest.raises(ValueError):
        nan_budget.complete(system="sys", user="usr")
    assert nan_budget.unmeasured is True
    assert usage_calls == []

    bad_type_budget = DocumentBudget(
        _RawUsageModel(10, {"bad": 1}), 10_000,
        on_usage=lambda _m, p, c: usage_calls.append((p, c)),
    )
    with pytest.raises(TypeError):
        bad_type_budget.complete(system="sys", user="usr")
    assert bad_type_budget.unmeasured is True
    assert usage_calls == []

    # #16588 review P3: incoming=0 with a non-empty prompt is unmeasured,
    # whereas incoming>0 with outgoing=0 is a valid metered zero-completion call.
    from tortoise.document_budget import DocumentBudgetUnmeasured
    zero_prompt_budget = DocumentBudget(
        _RawUsageModel(0, 1), 10_000,
        on_usage=lambda _m, p, c: usage_calls.append((p, c)),
    )
    with pytest.raises(DocumentBudgetUnmeasured):
        zero_prompt_budget.complete(system="sys", user="usr")
    assert zero_prompt_budget.unmeasured is True
    assert usage_calls == []

    zero_out_budget = DocumentBudget(
        _RawUsageModel(10, 0), 10_000,
        on_usage=lambda _m, p, c: usage_calls.append((p, c)),
    )
    zero_out_budget.complete(system="sys", user="usr")
    assert zero_out_budget.unmeasured is False
    assert usage_calls == [(10, 0)]

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)

    class _MultiPieceMalformedUsageModel(_V2SessionMock):
        def __init__(self):
            super().__init__()
            self.document_mode = True
            self.calls = 0
            self.provider = "mock"
            self.route = "mock"
            self.failover_used = False
            self.last_cost_usd = 0.0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            text = super().complete(
                system=system, user=user, max_tokens=max_tokens)
            if self.calls == 1:
                self.last_prompt_tokens = 12
                self.last_completion_tokens = 6
            else:
                self.last_prompt_tokens = float("nan")
                self.last_completion_tokens = 6
            return text

    multi_usage: list[tuple[int, int]] = []
    doc_text = (
        "## Piece One\n"
        + ("Enterprise annual seats are billed upfront with SSO support. " * 10)
        + "\n\n## Piece Two\n"
        "Malformed token telemetry on the second piece must fail closed.\n"
    )
    sdk = TortoiseSDK(db_path=str(tmp_path / "budget-nan.db"))
    try:
        extracted, meta = sdk._extract_session_v2(
            [{"role": "user", "content": doc_text}],
            "doc-nan",
            "2026-01-01T00:00:00Z",
            extract_mode="document",
            piece_chars=500,
            source_url="https://docs.example.com/nan",
            model_override=_MultiPieceMalformedUsageModel(),
            token_budget=500_000,
            on_usage=lambda _m, p, c: multi_usage.append((p, c)),
        )
        assert extracted == [], extracted
        assert meta["budget_unmeasured"] is True, meta
        assert meta["budget_exhausted"] is False, meta
        assert len(multi_usage) == 1, multi_usage
        point_count = sdk._get_proj().g.ro_query(
            "MATCH (p:Point) RETURN count(p)"
        ).result_set[0][0]
        assert point_count == 0, "unmeasured piece-2 leaked piece-1 writes"

        # P3: empty errors + budget.unmeasured reports usage unavailable.
        import tortoise.extractor_v2 as ev2

        def _fake_extract(model, *_a, **_kw):
            model.unmeasured = True
            return {"payload": {}, "errors": [], "warnings": []}

        monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)
        extracted_p3, meta_p3 = sdk._extract_session_v2(
            [{"role": "user", "content": "Short doc text."}],
            "doc-unmeasured-p3",
            "2026-01-01T00:00:00Z",
            extract_mode="document",
            token_budget=500_000,
        )
        assert extracted_p3 == []
        assert meta_p3["budget_unmeasured"] is True, meta_p3
        assert meta_p3["budget_exhausted"] is False, meta_p3
        assert meta_p3["errors"] == [], meta_p3
        assert any(
            "usage unavailable" in str(w) for w in meta_p3["warnings"]
        ), meta_p3
    finally:
        sdk.close()


def test_document_budget_stop_is_not_retried_by_complete(monkeypatch):
    """#16034 review P2: a DocumentBudgetStopped is a designed deferral, not a
    transient provider error — ``_complete`` must raise it on the first
    attempt instead of retrying with backoff sleeps."""
    import tortoise.extractor_v2 as ev2
    from tortoise.document_budget import DocumentBudgetExhausted

    monkeypatch.setattr(ev2, "_BACKOFF_BASE_S", 0.0)
    monkeypatch.setattr(ev2, "_BACKOFF_CAP_S", 0.0)

    class _StopModel:
        def __init__(self):
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            raise DocumentBudgetExhausted("Document extraction token budget exhausted")

    model = _StopModel()
    with pytest.raises(DocumentBudgetExhausted):
        ev2._complete(model, "sys", "usr", retries=2)
    assert model.calls == 1, (
        "a budget stop is a deferral, not a retryable provider failure; "
        f"_complete attempted it {model.calls} times")


def test_docs_job_budget_deferral_halts_walk(
        provisioned, ingest_base, monkeypatch):
    """#16034 review P2: a pre-call token-budget deferral (remaining > 0 but
    too small to send) must halt the hosted extraction walk instead of
    re-attempting every remaining staged document with backoff sleeps."""
    from tortoise.document_budget import DocumentBudget

    files = {
        "docs/a.md": "# A\nEnterprise annual seat pricing with SSO included.\n",
        "docs/b.md": "# B\nPlatform Team owns the billing strategy.\n",
        "docs/c.md": "# C\nOn-call runbooks cover the billing rollout.\n",
    }
    entries = []
    blobs: dict[str, bytes] = {}
    for path, body in files.items():
        data = body.encode("utf-8")
        entry = gh_docs_entry(path, data=data)
        entries.append(entry)
        blobs[entry["sha"]] = data
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1"],
        trees={"acme/repo1": {"main": {"sha": "tree-budget", "entries": entries}}},
        blobs=blobs)

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    # Positive but smaller than the S2 system prompt: the pre-call gate defers
    # without spending anything, so remaining_document_tokens stays > 0.
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({provisioned.org_id: 10}))
    import tortoise.extractor_v2 as ev2

    monkeypatch.setattr(ev2, "_BACKOFF_BASE_S", 0.0)
    monkeypatch.setattr(ev2, "_BACKOFF_CAP_S", 0.0)

    calls = {"complete": 0}
    orig_complete = DocumentBudget.complete

    def _counting_complete(self, *, system, user, max_tokens=None):
        calls["complete"] += 1
        return orig_complete(
            self, system=system, user=user, max_tokens=max_tokens)

    monkeypatch.setattr(DocumentBudget, "complete", _counting_complete)

    r = provisioned.tc.post("/v1/index/docs", json={
        "org": "acme", "repo": "repo1"})
    assert r.status_code == 200, r.text
    body = _poll_until(provisioned.tc, r.json()["job_id"], "completed")
    assert body["status"] == "completed", body
    assert body["documents_extracted"] == 0, body
    assert body["documents_pending"] >= 3, body
    assert body["extraction_failures"] == 0, body
    assert calls["complete"] == 1, (
        "a budget deferral must halt the walk after the first document, "
        f"not re-attempt every remaining doc (saw {calls['complete']})")


def test_ingest_document_text_keeps_source_kind_and_document_kind_distinct(
        tmp_path, monkeypatch):
    """#16034 review P3: preserving a document's genre must not write it as
    the :Source's sourceKind (§4.4 type vs genre axes)."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    sdk = TortoiseSDK(db_path=str(tmp_path / "doc-kind.db"))
    try:
        res = sdk._ingest_document_text(
            "# Decision\nUse seat pricing for all enterprise teams.",
            source_url="https://docs.example.com/adr-kind",
            source_kind="document",
            document_kind="decisionDoc",
        )
        assert res["status"] == "extracted", res
        row = sdk._get_proj().g.ro_query(
            "MATCH (s:Source {url: $u}) RETURN s.sourceKind, s.documentKind",
            params={"u": "https://docs.example.com/adr-kind"},
        ).result_set
        assert row and row[0][0] == "document", row
        assert row and row[0][1] == "decisionDoc", row
    finally:
        sdk.close()


def test_document_budget_stop_is_deferral_not_extraction_failure(
        tmp_path, monkeypatch):
    """#16034 review P2: a token-budget stop is a designed deferral — zero
    ``failed_sections``, zero points, and warnings name the deferral rather
    than a pseudo extraction failure (never counted as ``extraction_failures``)."""
    from tortoise.sdk import _V2SessionMock

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)

    class _BurnOnFirstPiece(_V2SessionMock):
        def __init__(self):
            super().__init__()
            self.document_mode = True
            self.calls = 0
            self.provider = "mock"
            self.route = "mock"
            self.failover_used = False
            self.last_cost_usd = 0.0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            text = super().complete(
                system=system, user=user, max_tokens=max_tokens)
            self.last_prompt_tokens = 100_000
            self.last_completion_tokens = 100_000
            return text

    sdk = TortoiseSDK(db_path=str(tmp_path / "budget-stop.db"))
    try:
        long_doc = (
            "## One\n"
            + ("Enterprise annual seats are billed upfront with SSO support. "
               * 12)
            + "\n\n## Two\n"
            "Second piece must never be reported as a failed section.\n"
        )
        model = _BurnOnFirstPiece()
        res = sdk._ingest_document_text(
            long_doc,
            source_url="https://docs.example.com/budget-stop",
            token_budget=60_000,
            piece_chars=500,
            point_model=model,
        )
        assert res["status"] == "stored_pending", res
        assert res["failed_sections"] == [], res
        assert res["points"] == 0, res
        warnings_text = " ".join(str(w) for w in res["warnings"])
        assert "deferred: token allowance exhausted" in warnings_text, res
        assert "failed extraction" not in warnings_text, res
        points = sdk._get_proj().g.ro_query(
            "MATCH (p:Point) RETURN count(p)"
        ).result_set[0][0]
        assert points == 0, "budget stop must write no over-budget points"
    finally:
        sdk.close()


def test_docs_indexing_offloads_extraction_under_background_capture_lane(
        provisioned, ingest_base, monkeypatch):
    """#16684/#16034: _run_docs_indexing runs under @_background_capture_embeds_async
    so offloaded extraction work inherits PRIORITY_LANE_BACKGROUND."""
    import tortoise.sdk as sdk_mod
    from tortoise.embed_seam import (
        PRIORITY_LANE_BACKGROUND,
        PRIORITY_LANE_INTERACTIVE_WRITE,
        current_write_priority_lane,
    )
    from tortoise.sdk import _V2SessionMock as _OrigV2Mock

    data = b"# Docs Guide\nEnterprise teams use annual contracts.\n"
    entry = gh_docs_entry("docs/guide.md", data=data)
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1"],
        trees={"acme/repo1": {"main": {"sha": "tree-v1", "entries": [entry]}}},
        blobs={entry["sha"]: data},
    )

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({provisioned.org_id: 1_000_000}),
    )

    class _MeasuredMock(_OrigV2Mock):
        def __init__(self):
            super().__init__()
            self.last_prompt_tokens = 1
            self.last_completion_tokens = 1
            self.last_cost_usd = 0.0
            self.provider = "mock"
            self.route = "mock"
            self.failover_used = False

        def complete(self, *, system, user, max_tokens=None):
            text = super().complete(
                system=system, user=user, max_tokens=max_tokens)
            self.last_prompt_tokens = max(1, len(system) + len(user))
            self.last_completion_tokens = max(1, len(text) // 4)
            return text

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _MeasuredMock)

    observed_lanes: list[str] = []
    orig_ingest = TortoiseSDK._ingest_document_text

    def _recording_ingest(self, *args, **kwargs):
        observed_lanes.append(current_write_priority_lane())
        return orig_ingest(self, *args, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_ingest_document_text", _recording_ingest)
    assert current_write_priority_lane() == PRIORITY_LANE_INTERACTIVE_WRITE

    resp = provisioned.tc.post("/v1/index/docs", json={"org": "acme", "repo": "repo1"})
    assert resp.status_code == 200, resp.text
    body = _poll_until(provisioned.tc, resp.json()["job_id"], "completed")
    assert body["documents_extracted"] == 1, body
    assert body["extraction_failures"] == 0, body
    assert observed_lanes == [PRIORITY_LANE_BACKGROUND], observed_lanes
    assert current_write_priority_lane() == PRIORITY_LANE_INTERACTIVE_WRITE


def test_document_budget_governs_connection_dispatch_classify_and_event_provenance(
        tmp_path, monkeypatch):
    """#16034 review P1/P2: connection_dispatch, kind_classifier, and post-S2
    halting honor DocumentBudget + usage metering, and document-mode Events omit
    synthetic sessionId / is_episodic=True."""
    import tortoise.extractor_v2 as ev2
    import tortoise.llm_choice as llm_choice
    import tortoise.s2_decision_seam as s2_seam
    import tortoise.sdk as sdk_mod
    from tortoise.sdk import _V2SessionMock as _OrigV2Mock

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "1")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "1")
    monkeypatch.setenv("TORTOISE_S2_DECISION_SEAM", "1")
    monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "1")
    monkeypatch.setenv("TORTOISE_S3_DISPATCH_JEV", "1")
    monkeypatch.setenv("TORTOISE_CLASSIFY_LATER", "1")
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)
    monkeypatch.setattr(ev2, "_BACKOFF_BASE_S", 0.0)
    monkeypatch.setattr(ev2, "_BACKOFF_CAP_S", 0.0)
    monkeypatch.setattr(ev2, "_s2_seam_armed", lambda: True)

    def _forbid_unbudgeted(*args, **kwargs):
        raise AssertionError("unbudgeted model constructed outside DocumentBudget")

    monkeypatch.setattr(llm_choice, "_build", _forbid_unbudgeted)
    monkeypatch.setattr(ev2, "_arm_s3_decider", _forbid_unbudgeted)
    monkeypatch.setattr(s2_seam, "vet_arbiter", _forbid_unbudgeted)
    monkeypatch.setattr(s2_seam, "classify_decider", _forbid_unbudgeted)

    class _MeasuredEntityEventMock(_OrigV2Mock):
        def __init__(self):
            super().__init__()
            self.last_prompt_tokens = 1
            self.last_completion_tokens = 1
            self.last_cost_usd = 0.0
            self.provider = "mock"
            self.route = "mock"
            self.failover_used = False

        def complete(self, *, system, user, max_tokens=None):
            if "GRAPH MAPPER" in system:
                payload = {
                    "entities": [
                        {"name": "Acme Corp", "kind": "core:organization",
                         "lifecycle": "created"},
                        {"name": "Platform Team", "kind": "core:team",
                         "lifecycle": "created"},
                    ],
                    "events": [
                        {"content": "Acme Corp formed Platform Team",
                         "eventKind": "core:occurrence",
                         "about_entities": ["Acme Corp", "Platform Team"]},
                    ],
                    "points": [
                        {"content": "Platform Team belongs to Acme Corp.",
                         "quote": "Platform Team belongs to Acme Corp.",
                         "pointKind": "statement",
                         "about_entities": ["Acme Corp", "Platform Team"]},
                    ],
                    "operators": [],
                }
                text = json.dumps(payload)
            elif "ENTITY RESOLUTION" in system:
                text = self._resolution_answer(user)
            else:
                text = "none"
            self.last_prompt_tokens = max(1, len(system) + len(user))
            self.last_completion_tokens = max(1, len(text))
            return text

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _MeasuredEntityEventMock)

    usage_events: list[tuple[int, int]] = []

    def _on_usage(_model, pt, ct):
        usage_events.append((pt, ct))

    sdk = TortoiseSDK(db_path=str(tmp_path / "doc-entity-event.db"))
    try:
        res = sdk._ingest_document_text(
            "Platform Team belongs to Acme Corp.",
            source_url="https://docs.example.com/org-chart",
            token_budget=500_000,
            on_usage=_on_usage,
        )
        assert res["status"] == "extracted", res
        assert usage_events, "expected DocumentBudget on_usage callbacks"
        ev_rows = sdk._get_proj().g.ro_query(
            "MATCH (e:Event) RETURN e.sessionId, e.is_episodic"
        ).result_set
        assert ev_rows, "expected extracted :Event node"
        assert all(r[0] is None and r[1] is None for r in ev_rows), ev_rows

        # Exhaust budget after piece 1 while piece 2 would normally continue:
        # classify / connection_dispatch must halt cleanly with 0 failed_sections.
        long_doc = (
            ("Platform Team belongs to Acme Corp. " * 40)
            + "\n\n"
            + ("Second section discusses annual seat pricing. " * 80)
        )
        probe_calls: list[int] = []

        def _probe_usage(_model, pt, ct):
            probe_calls.append(pt + ct)

        # Piece 1 needs ~piece_chars (1500) more prompt room than the short doc,
        # while +3000 total leaves too little for a second S2 call (~>15k system).
        tight_budget = usage_events[0][0] + usage_events[0][1] + 3_000
        res_tight = sdk._ingest_document_text(
            long_doc,
            source_url="https://docs.example.com/org-chart-tight",
            piece_chars=1500,
            token_budget=tight_budget,
            on_usage=_probe_usage,
        )
        assert probe_calls, "piece 1 should spend budget before exhaustion"
        assert res_tight.get("budget_exhausted") is True, res_tight
        assert res_tight.get("failed_sections") == [], res_tight
    finally:
        sdk.close()


def test_docs_job_metering_fault_halts_subsequent_repos(
        provisioned, ingest_base, monkeypatch):
    """#16034 review P2: budget_unmeasured in repo 1 sets extraction_halted
    across subsequent repos in the same /v1/index/docs job."""
    import tortoise.sdk as sdk_mod
    from tortoise.sdk import _V2SessionMock as _OrigV2Mock

    d1 = b"# Repo 1\nEnterprise teams use annual contracts.\n"
    d2 = b"# Repo 2\nPlatform teams manage production alerts.\n"
    e1 = gh_docs_entry("docs/one.md", data=d1)
    e2 = gh_docs_entry("docs/two.md", data=d2)
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1", "acme/repo2"],
        trees={
            "acme/repo1": {"main": {"sha": "t1", "entries": [e1]}},
            "acme/repo2": {"main": {"sha": "t2", "entries": [e2]}},
        },
        blobs={e1["sha"]: d1, e2["sha"]: d2},
    )

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({provisioned.org_id: 1_000_000}),
    )

    llm_calls: list[str] = []

    class _UnmeasuredMock(_OrigV2Mock):
        def complete(self, *, system, user, max_tokens=None):
            llm_calls.append(user)
            return super().complete(system=system, user=user, max_tokens=max_tokens)

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _UnmeasuredMock)

    resp = provisioned.tc.post("/v1/index/docs", json={"org": "acme"})
    assert resp.status_code == 200, resp.text
    body = _poll_until(provisioned.tc, resp.json()["job_id"], "completed")
    assert body["documents_indexed"] == 2, body
    assert body["documents_extracted"] == 0, body
    assert body["documents_pending"] == 2, body
    assert body["extraction_failures"] == 1, body
    assert len(llm_calls) == 1, (
        f"metering fault in repo 1 must halt repo 2 (saw {len(llm_calls)} calls)"
    )
    sdk_chk = _team_sdk(provisioned)
    try:
        from tortoise.file_indexer import derive_document_id
        org_root = GitHubDocsIndexer.org_root(provisioned.org_id)
        d2_id = derive_document_id(
            org_root / "acme" / "repo2" / "main" / "docs" / "two.md", org_root
        )
        row = sdk_chk._get_proj().g.ro_query(
            "MATCH (s:Source) WHERE s.id = $did OR s.url = $did "
            "RETURN s.needs_extraction",
            params={"did": d2_id},
        ).result_set
        assert row and row[0][0] is True, row
    finally:
        sdk_chk.close()


def test_document_budget_escalation_abort_and_prehalted_entity_resolution(monkeypatch):
    """#16034 review P2: length-truncation escalation hitting DocumentBudget
    propagates DocumentBudgetExhausted instead of converting it to _ParseError,
    and pre-halted resolve_entities holds unmatched entities cleanly."""
    import pytest

    import tortoise.extractor_v2 as ev2
    from tortoise.document_budget import DocumentBudget, DocumentBudgetExhausted

    monkeypatch.setattr(ev2, "_BACKOFF_BASE_S", 0.0)
    monkeypatch.setattr(ev2, "_BACKOFF_CAP_S", 0.0)

    class _TruncatingOnceModel:
        def __init__(self):
            self.last_prompt_tokens = 200
            self.last_completion_tokens = 100
            self.last_finish_reason = "stop"

        def complete(self, *, system, user, max_tokens=None):
            self.last_finish_reason = "length"
            return "{"  # unparseable truncated JSON; triggers escalation

    sys_p = "sys"
    usr_p = "usr"
    # Allow base attempt (output = 400 - 3 - 3 - 64 = 330 >= 1), then leave
    # 400 - 300 = 100 so escalation (output = 100 - 3 - 3 - 64 = 30 -> wait need <1: 350 - 300 = 50 -> 50 - 70 = -20 < 1).
    budget = DocumentBudget(_TruncatingOnceModel(), token_budget=350)
    with pytest.raises(DocumentBudgetExhausted):
        ev2._complete_parsed(
            budget, sys_p, usr_p, max_tokens=200, escalate=True, stats={}
        )

    assert budget.exhausted is True
    res = ev2.resolve_entities(
        [{"name": "Acme", "kind": "core:organization"}],
        {"entities": [{"id": "obj-1", "name": "Acme Corp", "kind": "core:organization"}]},
        model=budget,
    )
    assert res["new"] == [], res
    assert [h["name"] for h in res["held"]] == ["Acme"], res
    assert res["held"][0]["reason"] == ev2.HOLD_DISAMBIGUATION_UNDECIDED, res


def test_docs_job_reports_section_failure_before_mid_doc_budget_stop_and_zero_budget_schema(
        provisioned, ingest_base, monkeypatch, caplog):
    """#16034 review P2/P3: token_budget=0 includes structured budget/mode keys,
    and a real section error before mid-doc DocumentBudgetExhausted surfaces on
    hosted job extraction_failures/errors instead of being dropped under
    stored_pending."""
    import tortoise.extractor_v2 as ev2
    import tortoise.sdk as sdk_mod
    from tortoise.sdk import _V2SessionMock as _OrigV2Mock

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.setattr(ev2, "_BACKOFF_BASE_S", 0.0)
    monkeypatch.setattr(ev2, "_BACKOFF_CAP_S", 0.0)

    sdk0 = _team_sdk(provisioned)
    try:
        zero_res = sdk0._ingest_document_text(
            "Hello world.",
            source_url="https://docs.example.com/zero-cap",
            token_budget=0,
        )
        assert zero_res["status"] == "stored_pending", zero_res
        assert zero_res["budget_exhausted"] is True, zero_res
        assert zero_res["budget_unmeasured"] is False, zero_res
        assert zero_res["extract_mode"] == "document", zero_res
        assert zero_res["entities_written"] == 0, zero_res
        assert zero_res["operator_ids"] == [], zero_res
    finally:
        sdk0.close()

    para1 = "SectionOneMarker " + ("Alpha requirement text. " * 200)
    para2 = "SectionTwoBurn " + ("Beta pricing details. " * 200)
    para3 = "SectionThreeTail " + ("Gamma rollout notes. " * 200)
    doc_bytes = (para1 + "\n\n" + para2 + "\n\n" + para3).encode("utf-8")
    entry = gh_docs_entry("docs/partial-fail-budget.md", data=doc_bytes)
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1"],
        trees={"acme/repo1": {"main": {"sha": "t-partial", "entries": [entry]}}},
        blobs={entry["sha"]: doc_bytes},
    )

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({provisioned.org_id: 100_000}),
    )

    class _FailThenBurnModel(_OrigV2Mock):
        def __init__(self):
            super().__init__()
            self.last_prompt_tokens = 1
            self.last_completion_tokens = 1
            self.last_cost_usd = 0.0
            self.provider = "mock"
            self.route = "mock"
            self.failover_used = False

        def complete(self, *, system, user, max_tokens=None):
            if "SectionOneMarker" in (user or ""):
                raise RuntimeError("piece1 503")
            text = super().complete(system=system, user=user, max_tokens=max_tokens)
            if "SectionTwoBurn" in (user or ""):
                self.last_prompt_tokens = 100_000
                self.last_completion_tokens = 100_000
            else:
                self.last_prompt_tokens = max(1, len(system) + len(user))
                self.last_completion_tokens = max(1, len(text))
            return text

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _FailThenBurnModel)

    with caplog.at_level("WARNING"):
        resp = provisioned.tc.post("/v1/index/docs", json={"org": "acme", "repo": "repo1"})
        assert resp.status_code == 200, resp.text
        body = _poll_until(provisioned.tc, resp.json()["job_id"], "completed")
    assert body["documents_extracted"] == 0, body
    assert body["documents_pending"] >= 1, body
    assert body["extraction_failures"] == 1, body
    joined = " ".join(str(e) for e in body["errors"])
    assert "Document extraction failed" in joined, body["errors"]
    assert "err_" in joined, body["errors"]
    assert "piece1 503" not in joined, body["errors"]
    assert "RuntimeError" not in joined, body["errors"]
    assert "piece1 503" in caplog.text, caplog.text


def test_docs_job_preserves_frontmatter_and_stored_metadata_across_pending_extract_and_read_error(
        provisioned, ingest_base, monkeypatch):
    """#16588 review P2: /v1/index/docs preserves frontmatter topics/domain/title/kind
    across zero-budget pending marking and extraction, and never overwrites stored
    title/documentKind/topics/summary/_searchText when _doc_source_states fails."""
    import tortoise.sdk as sdk_mod
    from tortoise.file_indexer import derive_document_id
    from tortoise.sdk import _V2SessionMock as _OrigV2Mock

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)
    monkeypatch.delenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", raising=False)

    auth_adr_bytes = (
        b"---\n"
        b"title: Auth Architecture\n"
        b"type: adr\n"
        b'topics: ["oauth", "sso"]\n'
        b"domain: security\n"
        b"---\n"
        b"# Auth\n"
        b"All API clients use OAuth 2.0 with SSO enabled across workspaces.\n"
    )
    plain_note_bytes = (
        b"Workspace billing notes cover retention and invoice reconciliation.\n"
    )
    entries = [
        gh_docs_entry("docs/auth-adr.md", data=auth_adr_bytes),
        gh_docs_entry("docs/plain-note.md", data=plain_note_bytes),
    ]
    transport = MockGitHubDocsTransport(
        repos=["acme/repo1"],
        trees={"acme/repo1": {"main": {"sha": "tree-v1", "entries": entries}}},
        blobs={
            entries[0]["sha"]: auth_adr_bytes,
            entries[1]["sha"]: plain_note_bytes,
        },
    )

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubDocsIndexer, "_get_client", _fake_get_client)

    class _MeteredV2Mock(_OrigV2Mock):
        def __init__(self):
            super().__init__()
            self.last_prompt_tokens = 1
            self.last_completion_tokens = 1
            self.last_cost_usd = 0.0
            self.provider = "mock"
            self.route = "mock"
            self.failover_used = False

        def complete(self, *, system, user, max_tokens=None):
            text = super().complete(system=system, user=user, max_tokens=max_tokens)
            self.last_prompt_tokens = max(1, len(system) + len(user))
            self.last_completion_tokens = max(1, len(text))
            return text

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _MeteredV2Mock)

    org_root = GitHubDocsIndexer.org_root(provisioned.org_id)
    adr_did = derive_document_id(
        org_root / "acme" / "repo1" / "main" / "docs" / "auth-adr.md",
        org_root,
    )
    plain_did = derive_document_id(
        org_root / "acme" / "repo1" / "main" / "docs" / "plain-note.md",
        org_root,
    )

    def _read_source_meta(did: str):
        sdk_chk = _team_sdk(provisioned)
        try:
            rows = sdk_chk._get_proj().g.ro_query(
                "MATCH (s:Source) WHERE s.id = $did OR s.url = $did "
                "RETURN s.needs_extraction, s.title, s.documentKind, "
                "s.topics, s.domain, s.summary, s._searchText",
                params={"did": did},
            ).result_set
            assert rows, f"expected :Source for {did}"
            return rows[0]
        finally:
            sdk_chk.close()

    # Part A1: zero-budget run marks both pending while preserving frontmatter metadata.
    r1 = provisioned.tc.post("/v1/index/docs", json={"org": "acme", "repo": "repo1"})
    assert r1.status_code == 200, r1.text
    b1 = _poll_until(provisioned.tc, r1.json()["job_id"], "completed")
    assert b1["documents_pending"] >= 1, b1

    adr_pending = _read_source_meta(adr_did)
    assert adr_pending[0] is True, adr_pending
    assert adr_pending[1] == "Auth Architecture", adr_pending
    assert adr_pending[2] == "adr", adr_pending
    assert list(adr_pending[3] or []) == ["oauth", "sso"], adr_pending
    assert adr_pending[4] == "security", adr_pending
    assert "oauth" in str(adr_pending[6] or "").lower(), adr_pending
    assert "sso" in str(adr_pending[6] or "").lower(), adr_pending

    # Part A2: funded extraction clears needs_extraction and keeps frontmatter metadata.
    monkeypatch.setenv(
        "TORTOISE_GITHUB_DOCS_TOKEN_LIMITS",
        json.dumps({provisioned.org_id: 1_000_000}),
    )
    r2 = provisioned.tc.post("/v1/index/docs", json={"org": "acme", "repo": "repo1"})
    assert r2.status_code == 200, r2.text
    b2 = _poll_until(provisioned.tc, r2.json()["job_id"], "completed")
    assert b2["documents_extracted"] == 2, b2
    assert b2["documents_pending"] == 0, b2

    adr_done = _read_source_meta(adr_did)
    assert adr_done[0] is False, adr_done
    assert adr_done[1] == "Auth Architecture", adr_done
    assert adr_done[2] == "adr", adr_done
    assert list(adr_done[3] or []) == ["oauth", "sso"], adr_done
    assert adr_done[4] == "security", adr_done
    assert "oauth" in str(adr_done[6] or "").lower(), adr_done
    assert "sso" in str(adr_done[6] or "").lower(), adr_done

    # Part B: transient ro_query error during zero-budget re-run must not clobber
    # custom stored metadata on plain-note.md with stem/'brief'/[].
    sdk_seed = _team_sdk(provisioned)
    try:
        from tortoise.api import EventAPI
        from tortoise.ids import ulid
        from tortoise.sdk import _InMemoryEventLog

        row_url = sdk_seed._get_proj().g.ro_query(
            "MATCH (s:Source) WHERE s.id = $did OR s.url = $did RETURN s.url",
            params={"did": plain_did},
        ).result_set
        plain_url = row_url[0][0] if row_url and row_url[0] else plain_did
        log_seed = sdk_seed._get_event_log() or _InMemoryEventLog()
        api_seed = EventAPI(
            log_seed,
            initiated_by="extractor",
            agent_id="hosted-docs-index",
            projection=sdk_seed._get_proj(),
        )
        api_seed.add_document(
            doc_id=plain_did,
            title="Custom Stored Title",
            document_kind="decisionDoc",
            topics=["billing", "retention"],
            summary="Stored executive summary",
            event_id=str(ulid()),
            needs_extraction=False,
            source_url=plain_url,
            suppress_embedding=True,
        )
    finally:
        sdk_seed.close()

    monkeypatch.delenv("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", raising=False)
    from tortoise.projection import _GuardedGraph

    fail_state = {"active": True, "attempts": 0}
    orig_ro = _GuardedGraph.ro_query

    def _flaky_ro(self, cypher, *args, **kwargs):
        if fail_state["active"] and "s.id IN $ids" in str(cypher):
            fail_state["attempts"] += 1
            raise RuntimeError("transient graph read error")
        return orig_ro(self, cypher, *args, **kwargs)

    monkeypatch.setattr(_GuardedGraph, "ro_query", _flaky_ro)
    r3 = provisioned.tc.post("/v1/index/docs", json={"org": "acme", "repo": "repo1"})
    assert r3.status_code == 200, r3.text
    _poll_until(provisioned.tc, r3.json()["job_id"], "completed")
    fail_state["active"] = False
    assert fail_state["attempts"] >= 1, fail_state

    plain_after = _read_source_meta(plain_did)
    assert plain_after[1] == "Custom Stored Title", plain_after
    assert plain_after[2] == "decisionDoc", plain_after
    assert list(plain_after[3] or []) == ["billing", "retention"], plain_after
    assert plain_after[5] == "Stored executive summary", plain_after
    assert "billing" in str(plain_after[6] or "").lower(), plain_after
    assert "retention" in str(plain_after[6] or "").lower(), plain_after
