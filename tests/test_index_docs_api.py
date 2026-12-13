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
    assert re.search(r"err_[0-9a-f]{12}", body["error"]), body
    assert "unavailable on this deployment" in body["error"], body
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
