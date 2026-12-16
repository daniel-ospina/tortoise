#!/usr/bin/env python3
"""ci_storage_prune — reclaim the THREE GitHub Surfaces that bill a public repo (#15851).

WHY THIS EXISTS
---------------
On 2026-12-10 `daniel-ospina/tortoise` held **350,349 active artifacts** (~30 GB at a
measured ~85 KB average, `$0.25/GB-month`) and **10.54 GB of Actions cache** across 247
caches — the second item is OVER the 10 GB free per-repo allowance, i.e. the moment it
crosses, every stored byte bills. The repo is PUBLIC, so standard hosted runner minutes
report `0.0` billable: **storage is the direct billing driver, not compute** (#15851).

The root cause was not a policy that was decided and ignored — it was that NOTHING
DECLARED ONE. Of the tree's eighteen `actions/upload-artifact@v4` steps, sixteen omitted
`retention-days` entirely — so the platform default (90 days, the repo's own ceiling)
applied — and the two that declared a window pinned 90 and 14 days. Setting the windows
(done in the same change) stops the
BLEED; this tool drains what already accumulated, because the installed base does not
expire until its own original 90-day deadline — and at ~4,000 artifacts/day that tail is
~30 GB for three months.

⛔ WHY IT DELETES WORKFLOW RUNS, NOT ARTIFACTS (the whole performance argument)
-------------------------------------------------------------------------------
Deleting artifacts one by one is `DELETE /actions/artifacts/{id}` — 350k requests, and
GitHub's artifact listing pages stop resolving past ~page 10 of 100 (measured: page 10
answers, page 100 fails), so a single pass cannot even ENUMERATE the backlog it is
supposed to drain. Deleting the RUN deletes its artifacts, its logs and its check-runs in
ONE request (`DELETE /actions/runs/{id}`), and the run listing takes a `created=<cutoff`
filter, so the work is proportional to RUNS (thousands), not to artifacts (hundreds of
thousands). That is the difference between work proportional to RUNS (thousands of
requests) and work proportional to ARTIFACTS (hundreds of thousands) — the duration it
implies is derived ONCE, in `docs/ops/ci-storage-retention.md` §4 (~16 days on the repo
token's 1,000 requests/hour), and deliberately not restated here, so the two cannot
contradict each other again.

The retention windows now declared in the workflows are what keeps the backlog from
regrowing; this tool is the drain, and it is idempotent — a second pass finds nothing.

THREE SCOPES, EACH ITS OWN DECISION
-----------------------------------
``runs``      delete COMPLETED workflow runs older than ``--run-keep-days`` (default 7).
              This is the artifact+log drain. A run that is NOT ``completed`` is never
              touched: deleting it would CANCEL live CI, and a cleanup tool that cancels
              someone's job is a bigger defect than the bill it saves. For the same reason
              the head SHAs of every OPEN pull request are exempt: deleting one of their
              runs takes its CHECK-RUNS with it, i.e. it mutates a live PR's check state
              (measured 2026-12-11: four open PRs were already past the 7-day cutoff), and
              a check-run the merge rail cannot resolve is UNKNOWN, which BLOCKS.
``caches``    bound the repo's active cache usage under ``--cache-target-bytes``
              (default 9 GiB, i.e. 1 GiB of headroom under the 10 GB free allowance).
              STALENESS is the gate (a cache touched inside ``--cache-keep-minutes`` is
              never a candidate); within the stale set the default order is LARGEST FIRST,
              not LRU — measured on this repo, an oldest-first sweep freed 8.8 MB across
              100 deletions against a 1.03 GB overage, because the LRU tail is ~88 KB
              `pytest-lastfailed-*` churn while the bytes sit in a few large `uv`/`pip`
              caches. ``--cache-order lru`` is available and is not the default.
              ``--cache-keep-min`` and ``--cache-keep-minutes`` are floors that stop the
              sweep from evicting a working set to hit a number.
``packages``  prune superseded GHCR container versions, keeping the newest
              ``--package-keep`` per package plus every version carrying a protected tag.
              ⛔ This scope needs a credential with ``read:packages`` (and ``packages:
              write`` to delete). A repo ``GITHUB_TOKEN`` has the WRITE half only where
              the package is linked to the repository, and a user-namespaced package
              routinely refuses the LIST — which is why ``Unmeasured`` exists (below)
              instead of a silent zero.

DRY RUN IS THE DEFAULT, AND THERE IS NO ``--force``
---------------------------------------------------
``--apply`` is the only arming flag. The default prints the plan and deletes nothing.
There is deliberately no bypass: the arming flag is the whole authorisation, so a typo
can only produce a plan.

Exit codes (a caller can act on these without parsing prose)
-----------------------------------------------------------
``0``  every requested scope was measured and applied (or had nothing to do).
``3``  at least one scope was UNMEASURED — the API refused it (403/404/rate-limited) and
       the report NAMES the reason. ⛔ Not a success: a scope that could not be read is
       not a scope that was clean, and this is the difference between "pruned" and "did
       not look". The scopes that WERE measured have still been applied.
``2``  ⛔ argparse's own USAGE code (a bad flag, a non-integer ``--run-keep-days``) — the
       contract records it here so the next caller does not invent it, and NEVER as a
       verdict: a workflow that greened ``2`` would green a renamed flag that drained
       nothing (the trap ``tools/gh_write_preflight.py`` documents).
``1``  a delete was attempted and FAILED (the surface was reachable, the mutation was
       not accepted). The count and the first few failures are in the report.

Usage
-----
    # plan only (default scope: runs + caches) — prints what would go
    uv run python tools/ci_storage_prune.py

    # the drain: runs older than 7 days + caches above 9 GiB
    uv run python tools/ci_storage_prune.py --scope runs --scope caches --apply

    # GHCR (needs a read:packages credential; operator use)
    GH_TOKEN=… uv run python tools/ci_storage_prune.py --scope packages \\
        --package tortoise-selfhost --package-keep 5 --apply
"""

from __future__ import annotations

import sys

# ⛔ THE #5128 ENTRY-POINT CONTRACT: refuse an old interpreter BEFORE every other import.
# `from datetime import UTC` below is 3.11+, and a module-level import raises ImportError on an
# older interpreter before a LATER guard could ever run — so the guard has to be the first
# statement, not merely an early one. `tests/test_entry_point_python_guard.py` pins the exact
# preamble for every `tools/*.py`, and this file is one of them (#15851).
if sys.version_info < (3, 12):  # noqa: UP036 -- intentional RUNTIME guard
    print(
        f"tools/ci_storage_prune.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/ci_storage_prune.py`",
        file=sys.stderr,
    )
    raise SystemExit(70)

import argparse
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"

#: 9 GiB — 1 GiB of headroom under the 10 GB free per-repo allowance (#15851).
DEFAULT_CACHE_TARGET_BYTES = 9 * 1024**3
#: Runs older than this are drained. 7 days is >1,700x the window the only cross-run
#: artifact consumer (`ci-timing.yml`'s weekly sample of the LATEST push run) needs.
#: The open-PR listing's page bound (100 PRs/page). A cap REACHED with a full last page
#: is REFUSED rather than silently shortening the set — see `_open_pull_request_heads`.
_OPEN_PR_PAGE_CAP = 10

#: ⛔ A WALL-CLOCK bound, because the attempt cap bounds the COUNT and not the CLOCK.
#: A counted attempt is 1 request + 1 s pace ONLY for the non-retried refusal class. For
#: the retried class (a rate-limit 403, 429, 502/503, transport) one attempt is 3 requests
#: and its backoff, so 400 attempts can exceed the job's `timeout-minutes: 30` — and a run
#: killed at the timeout writes NO report, which loses the counters the whole design exists
#: to keep. Under the timeout with margin, so the pass always RETURNS a report.
DEFAULT_MAX_SECONDS = 1200.0

DEFAULT_RUN_KEEP_DAYS = 7
#: ⛔ THE BUDGET IS 1,000 REQUESTS/HOUR PER REPOSITORY — that is `GITHUB_TOKEN`'s
#: documented limit, NOT the 5,000/hour a PAT gets, and this tool is normally run with the
#: repo token. A pass stops here so it cannot burn the whole bucket and starve every other
#: job in the repo that draws on `github.token` (`python-ci.yml`'s canary-streak does).
#: README: two passes an hour at 300 is ~600 run deletes/hour + listings ≈ 650
#: requests/hour, leaving ~35 % headroom on the 1,000 req/hour bucket.
#: `truncated: true` in the report means there is more to do — re-run.
DEFAULT_MAX_DELETES = 300
#: Never evict below this many caches, nor one touched inside this window: a live job's
#: restored cache must not be pulled out from under it to hit a byte target.
DEFAULT_CACHE_KEEP_MIN = 40
DEFAULT_CACHE_KEEP_MINUTES = 60
#: GHCR: keep the newest N versions per package (plus protected-tag versions).
DEFAULT_PACKAGE_KEEP = 5

_SLEEP = time.sleep

#: GitHub's best-practice guide: "If you are making a large number of POST, PATCH, PUT, or
#: DELETE requests, wait at least one second between each request." A drain issues up to
#: `--max-deletes` of them back-to-back; without this it trips the SECONDARY rate limit,
#: whose answer is a 403 (not a 429) and which would abort the pass mid-way.
MUTATION_PACE_S = 1.0


def _pace(deadline: float | None = None) -> None:
    """Sleep the documented gap between mutations. Never called on a read.

    Clamped to the pass deadline: an unclamped pace lets every arm overrun the bound by up
    to one gap, which is how the packages arm overshot its clock by ~1 s per remaining
    version.
    """
    _sleep_clamped(MUTATION_PACE_S, deadline)


class Unmeasured(Exception):
    """A scope could not be read. Never a clean result — see the module docstring.

    ``report`` carries whatever the scope ACCUMULATED before it was refused: a drain that
    deleted 800 runs and then hit a rate limit must report those 800, or the summary says
    nothing happened while the artifacts are gone.
    """

    def __init__(self, message: str, report: dict | None = None):
        super().__init__(message)
        self.report = report


class DeleteFailed(Exception):
    """A mutation was accepted for attempt and refused by the API."""


class DeadlineReached(Exception):
    """The PASS ran out of wall clock. Not a refusal, and not an unmeasured read.

    ⛔ It must never travel as an HTTP status. Returned as ``(0, {...})`` every mutation
    call site classified it as "not in (200, 204, 404)" and appended a FAILURE, so the tick
    that honoured its own bound redded with a fabricated "delete refused by the API" — and
    on the READ path it surfaced as ``Unmeasured("... refised (HTTP 0 ...)")``, telling an
    operator to re-mint a credential for a read that was never attempted. Both are the
    misdiagnosis this exception exists to make impossible; the repo's precedent is
    ``ci_catch_history.GhClient``'s ``WalkBoundReached``.
    """


# ── transport ────────────────────────────────────────────────────────────────


def _token() -> str:
    """The credential, or a refusal that NAMES the missing variable.

    ``GH_TOKEN`` then ``GITHUB_TOKEN`` — the same precedence ``gh`` uses, and the same
    trap: an exported read-only token shadows the stored one, so a caller that gets a
    403 here should read `tools/gh_write_preflight.py`'s note before re-minting.
    """
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    raise SystemExit(
        "ci_storage_prune: no credential. Set GH_TOKEN (or GITHUB_TOKEN) to a token "
        "with 'repo' (or 'public_repo') for --scope runs/caches — reading and deleting "
        "workflow RUNS needs Actions write, NOT the 'workflow' scope, which GitHub "
        'documents as "the ability to add and update GitHub Actions workflow files" — '
        "and 'read:packages' ('packages: write' to delete) for --scope packages."
    )


def _now() -> float:
    """The pass's clock. A seam so the wall-clock bound is TESTABLE without sleeping."""
    return time.monotonic()


def _request(
    method: str,
    path: str,
    *,
    token: str,
    timeout: float = 60.0,
    retries: int = 2,
    deadline: float | None = None,
) -> tuple[int, object]:
    """One API call. Returns ``(status, payload)``; never raises on an HTTP status.

    A non-2xx answer is DATA here, not an exception: the caller decides whether it means
    UNMEASURED or FAILED, and both are reported rather than raised out of the program.
    Retries cover the transient class (429/502/503) AND a RATE-LIMIT 403 — the body is the
    discriminator, because a credential 403 must not be retried but aborting a working
    drain on a secondary limit is worse. A credential 403 is never retried.

    ⛔ ``deadline`` (a ``_now()`` stamp) is what makes the pass bound REAL. A per-call
    timeout alone does not bound a walk: with 2 retries x 60 s backoff one call is ~121 s,
    so a check made only BETWEEN pages lets a single page outrun any budget. When a deadline
    is supplied each attempt's timeout is clamped to the time left, each BACKOFF is clamped
    to it, and an attempt that would begin after it is not made at all.
    """
    url = path if path.startswith("http") else f"{API_ROOT}{path}"
    data = None
    if method in ("POST", "PUT", "PATCH"):
        data = b"{}"
    attempt = 0
    while True:
        # ⛔ Not just the caller's between-page check: an attempt that would BEGIN past the
        # deadline is not made at all, and the ones that do run are clamped to the time
        # left. Without this a page of 100 throttled DELETEs outran a 1200 s bound by 10x.
        if deadline is not None:
            left = deadline - _now()
            if left <= 0:
                raise DeadlineReached(
                    "the pass reached its wall-clock bound before this request — "
                    "truncated, not refused and not unmeasured"
                )
            timeout = max(0.1, min(timeout, left))
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", API_VERSION)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
            raw = exc.read().decode("utf-8", "replace")
            payload: object
            try:
                payload = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                payload = {"message": raw[:400]}
            # `retry-after` is authoritative when present: GitHub asks for a specific wait
            # during a conjunction, and a hardcoded 60 s is both too short (it asks again)
            # and spent against the same 1,000 req/h bucket this drain's budget assumes.
            retry_after = _retry_after(exc.headers) if exc.headers else None
            if exc.code in (429, 502, 503) and attempt < retries:
                attempt += 1
                _sleep_clamped(retry_after or min(30.0, 2.0**attempt), deadline)
                continue
            # ⛔ A RATE LIMIT IS A 403 AS OFTEN AS A 429. GitHub: "If you exceed your
            # primary rate limit, you will receive a 403 or 429 response… If you exceed a
            # secondary rate limit, you will receive a 403 or 429 response." Retrying a
            # CREDENTIAL 403 just spends budget, but bucketing a rate-limit 403 with it
            # aborts a drain that was working — the BODY is the discriminator, so only a
            # rate-limit refusal is retried.
            if _is_rate_limit(exc.code, payload) and attempt < retries:
                attempt += 1
                # ⛔ GitHub's own guidance for a secondary limit: wait AT LEAST A MINUTE
                # (or honour `retry-after`, which wins when present). Backing off at 5 s
                # triples the request count against the same 1,000 req/h bucket the
                # workflow's budget argument assumes.
                _sleep_clamped(retry_after or 60.0, deadline)
                continue
            return exc.code, payload
        except urllib.error.URLError as exc:  # type: ignore[attr-defined]
            if attempt < retries:
                attempt += 1
                _sleep_clamped(min(30.0, 2.0**attempt), deadline)
                continue
            return 0, {"message": f"transport: {exc.reason}"}


def _retry_after(headers: object) -> float | None:
    """The server's own wait, when it states one. A malformed value is ignored."""
    try:
        raw = headers.get("retry-after")  # type: ignore[union-attr]
        return float(raw) if raw is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _sleep_clamped(seconds: float, deadline: float | None) -> None:
    """Sleep, but never past the pass deadline — a backoff must not outlive the bound."""
    if deadline is not None:
        seconds = min(seconds, max(0.0, deadline - _now()))
    if seconds > 0:
        _SLEEP(seconds)


def _message(payload: object) -> str:
    if isinstance(payload, dict):
        return str(payload.get("message") or payload)[:300]
    return str(payload)[:300]


def _is_rate_limit(status: int, payload: object) -> bool:
    """Whether an API answer is a rate limit rather than a credential/permission refusal.

    GitHub returns **429** for a primary limit and **403** with a body naming either
    "rate limit" or "abuse" for primary/secondary limits. A credential 403 ("forbidden",
    "Resource not accessible by integration") must NOT be classified as a rate limit: it
    is a real refusal the caller has to fix, not a soft stop.
    """
    if status == 429:
        return True
    if status != 403:
        return False
    text = _message(payload).lower()
    if "rate limit" in text or "abuse" in text:
        return True
    try:
        serialized = json.dumps(payload, default=str).lower()
    except (TypeError, ValueError):
        serialized = ""
    return "rate limit" in serialized or "abuse" in serialized


def _repo_slug(explicit: str | None) -> str:
    """``owner/name`` from ``--repo`` or the checkout's ``origin``."""
    if explicit:
        if re.fullmatch(r"[^/\s]+/[^/\s]+", explicit):
            return explicit
        raise SystemExit(
            f"ci_storage_prune: --repo must be owner/name or a checkout path, got {explicit!r}"
        )
    try:
        url = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise SystemExit(
            "ci_storage_prune: --repo not given and no git origin could be read "
            f"({exc}). Pass --repo owner/name."
        ) from exc
    match = re.search(r"[:/]([^/:\s]+/[^/:\s]+?)(?:\.git)?/?$", url)
    if not match:
        raise SystemExit(f"ci_storage_prune: cannot parse an owner/name from origin {url!r}")
    return match.group(1)


def _iso_days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── scope: workflow runs (the artifact + log drain) ──────────────────────────


def _open_pull_request_heads(repo: str, *, token: str, deadline: float | None = None) -> set[str]:
    """The head SHAs of every OPEN pull request (bounded, and a refusal is reported).

    A refused read raises ``Unmeasured`` rather than returning an empty set: an empty set
    means "no PR is in flight", and a drain that assumed that on a failed read would delete
    exactly the runs the guard exists to protect — the fail-open shape this tool refuses
    everywhere else.
    """
    heads: set[str] = set()
    page = 1
    while True:
        if page > _OPEN_PR_PAGE_CAP:
            # ⛔ The cap was reached with a FULL last page, so the open-PR set may be
            # TRUNCATED. This is the one enumeration whose truncation makes `prune_runs`
            # delete an OPEN PR's runs — taking their check-runs with them, which the
            # module docstring calls a bigger defect than the bill it saves. The same file
            # refuses to fold a bounded enumeration to "converged" for
            # `workflow_runs`/`actions_caches`, and reports `truncated` for the run cap;
            # this arm gets the same treatment instead of a silent short set.
            raise Unmeasured(
                f"open-PR listing reached its {_OPEN_PR_PAGE_CAP}-page cap with a FULL "
                "last page — the open-PR set may be truncated, so a live PR's runs cannot "
                "be told from history. Raise the cap before draining."
            )
        status, payload = _request(
            "GET",
            f"/repos/{repo}/pulls?state=open&per_page=100&page={page}",
            token=token,
            deadline=deadline,
        )
        if status != 200 or not isinstance(payload, list):
            raise Unmeasured(
                f"open-PR listing refused (HTTP {status}: {_message(payload)}) at page "
                f"{page} — cannot tell a live PR's runs from history"
            )
        for pr in payload:
            sha = str(((pr or {}).get("head") or {}).get("sha") or "")
            if sha:
                heads.add(sha)
        if len(payload) < 100:
            break
        page += 1
    return heads


def prune_runs(
    repo: str,
    *,
    token: str,
    keep_days: float = DEFAULT_RUN_KEEP_DAYS,
    max_deletes: int = DEFAULT_MAX_DELETES,
    apply: bool = False,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    deadline: float | None = None,
) -> dict:
    """Delete COMPLETED runs created before the cutoff. Returns a report dict."""
    if deadline is None:
        deadline = _now() + max_seconds
    cutoff = _iso_days_ago(keep_days)
    # ⛔ AN OPEN PR's RUNS ARE NOT HISTORY YET. Deleting one takes its CHECK-RUNS with it
    # (the premise this workflow is built on), which mutates a live PR's check state — and
    # `tools/merge_throughput.py` treats an unresolvable check-run as UNKNOWN, which BLOCKS.
    # Measured 2026-12-11: four open PRs (#14370, #14707, #15245, #15329) were already past
    # the 7-day cutoff. One cheap listing makes the sweep safe to run while PRs are in flight.
    try:
        open_pr_heads = _open_pull_request_heads(repo, token=token, deadline=deadline)
    except DeadlineReached:
        # Nothing has been deleted yet: return the (empty) report with the bound recorded
        # rather than letting the exception escape as a traceback.
        return _runs_report(
            cutoff,
            keep_days,
            0,
            0,
            not apply,
            0,
            True,
            [],
            deadline_hit=True,
        )
    query = urllib.parse.urlencode({"created": f"<{cutoff}", "per_page": 100})
    deleted = 0
    skipped_incomplete = 0
    skipped_open_pr = 0
    failures: list[dict] = []
    examined = 0
    page = 1
    truncated = False
    deadline_hit = False
    rate_limited = False
    rate_limit_detail: str | None = None

    while deleted + len(failures) < max_deletes:
        # ⛔ The CLOCK, not only the count (see `DEFAULT_MAX_SECONDS`). Returning with
        # `truncated` set writes the report; being KILLED at the job timeout does not.
        # `deadline_hit` must be set too: `truncated` alone makes the workflow's verdict
        # read "run cap reached — the next tick continues the drain", so an operator
        # diagnosing a non-converging drain raises `--max-deletes` (spending more of the
        # 1,000 req/h bucket) when the binding limit is TIME.
        if _now() >= deadline:
            truncated = True
            deadline_hit = True
            break
        try:
            status, payload = _request(
                "GET",
                f"/repos/{repo}/actions/runs?{query}&page={page}",
                token=token,
                deadline=deadline,
            )
        except DeadlineReached:
            # A read the bound prevented is TRUNCATED, not unmeasured: `Unmeasured` is this
            # tool's word for a 403/404/rate-limited read and would send an operator to
            # re-mint a credential for a request that was never made.
            deadline_hit = True
            truncated = True
            break
        if status != 200 or not isinstance(payload, dict):
            # Carry what this pass ALREADY did: a drain that deleted 800 runs and then hit
            # a rate limit must report those 800, or the summary says nothing happened while
            # the artifacts are gone.
            raise Unmeasured(
                f"runs listing refused (HTTP {status}: {_message(payload)}) at page {page}",
                _runs_report(
                    cutoff,
                    keep_days,
                    examined,
                    deleted,
                    not apply,
                    skipped_incomplete,
                    truncated,
                    failures,
                    skipped_open_pr=skipped_open_pr,
                    rate_limited=rate_limited,
                    rate_limit_detail=rate_limit_detail,
                ),
            )
        # ⛔ A 200 whose LISTING KEY is missing is schema drift, not "nothing left to
        # drain". Folding it to [] made `examined=0 / truncated=False / exit 0` — the
        # workflow's summary then printed `storage retention: complete` and went green
        # over a backlog that was never enumerated. This is the same refusal `_cache_usage`
        # makes for `active_caches_size_in_bytes` two functions away, on the same path.
        if "workflow_runs" not in payload:
            raise Unmeasured(
                f"runs listing answered 200 without `workflow_runs` at page {page} "
                f"(keys: {sorted(payload)[:6]}) — cannot tell converged from unreadable",
                _runs_report(
                    cutoff,
                    keep_days,
                    examined,
                    deleted,
                    not apply,
                    skipped_incomplete,
                    truncated,
                    failures,
                    skipped_open_pr,
                    rate_limited=rate_limited,
                    rate_limit_detail=rate_limit_detail,
                ),
            )
        runs = payload.get("workflow_runs") or []
        if not runs:
            break
        page_deletes = 0
        for run in runs:
            # ⛔ INSIDE the row loop, not only once per page. A page is 100 rows and each
            # DELETE can cost a pace plus a retried backoff, so a between-pages-only check
            # let ONE page outrun a 1200 s bound by 10x (measured) — and a pass killed at
            # the job timeout writes no report at all. The cache arm already checked per
            # candidate; this is the same bound in the loop that actually spends the time.
            if _now() >= deadline:
                truncated = True
                deadline_hit = True
                break
            examined += 1
            if str(run.get("status")) != "completed":
                # ⛔ NEVER delete a live run: DELETE /actions/runs/{id} on a queued or
                # in-progress run CANCELS it, and a cleanup tool must not cancel CI.
                skipped_incomplete += 1
                continue
            created = str(run.get("created_at") or "")
            head_sha = str(run.get("head_sha") or "")
            # ⛔ The ONLY guards standing between this loop and a wrong delete are these two
            # fields, so a row missing either must be SKIPPED, never defaulted: `"" >= cutoff`
            # is False (the row would proceed to delete) and `"" `is never in the open-PR set
            # (the exemption would silently not apply). Every other read in this file refuses
            # schema drift rather than folding it — these two must too.
            if not created or not head_sha:
                skipped_incomplete += 1
                continue
            if created >= cutoff:  # defensive: the filter already bounds this
                continue
            if head_sha in open_pr_heads:
                skipped_open_pr += 1
                continue
            if not apply:
                deleted += 1
                page_deletes += 1
            else:
                _pace(deadline)
                try:
                    rc, body = _request(
                        "DELETE",
                        f"/repos/{repo}/actions/runs/{run['id']}",
                        token=token,
                        deadline=deadline,
                    )
                except DeadlineReached:
                    # The bound fired between rows: END the pass with a truncation. This
                    # must not be recorded as a refused delete — that redded the tick with
                    # a fabricated failure on the very pass the bound exists for.
                    deadline_hit = True
                    truncated = True
                    break
                if rc in (204, 200):
                    deleted += 1
                    page_deletes += 1
                elif rc == 404:
                    # Already gone (a concurrent sweep, or the retention setting
                    # expired it). That is the goal state, not a failure.
                    deleted += 1
                    page_deletes += 1
                elif _is_rate_limit(rc, body):
                    # ⛔ Bounded soft-stop: retries are exhausted, so hammering the same
                    # bucket only burns budget and produces a red tick. Record the stop,
                    # keep what this pass already deleted, and break out of BOTH loops.
                    truncated = True
                    rate_limited = True
                    rate_limit_detail = f"HTTP {rc}: {_message(body)}"
                    break
                else:
                    failures.append({"run": run.get("id"), "status": rc, "message": _message(body)})
            if deleted + len(failures) >= max_deletes:
                truncated = True
                break
        if truncated:
            break  # Deleting shifts the page window, so re-read page 1 when THIS page produced a
        # deletion, and advance when it did not. ⛔ The counter is per-PAGE, not
        # cumulative: a page whose rows are all undeletable (queued runs, or newer than
        # the cutoff) must ADVANCE, and testing the running total instead re-reads page 1
        # forever — an unbounded loop against a live API (caught by the fixture below).
        if apply and page_deletes:
            page = 1
        else:
            page += 1
        if page > 30:  # deep pages stop resolving (measured); re-run instead
            truncated = True
            break

    return _runs_report(
        cutoff,
        keep_days,
        examined,
        deleted,
        not apply,
        skipped_incomplete,
        truncated,
        failures,
        skipped_open_pr=skipped_open_pr,
        deadline_hit=deadline_hit,
        rate_limited=rate_limited,
        rate_limit_detail=rate_limit_detail,
    )


def _runs_report(
    cutoff: str,
    keep_days: float,
    examined: int,
    deleted: int,
    dry_run: bool,
    skipped_incomplete: int,
    truncated: bool,
    failures: list,
    skipped_open_pr: int = 0,
    deadline_hit: bool = False,
    rate_limited: bool = False,
    rate_limit_detail: str | None = None,
) -> dict:
    """ONE report shape, used by the normal return AND the mid-pass refusal.

    ⛔ The refusal path must carry the counters, or a pass that deleted 800 runs and was
    then rate-limited reports *nothing* while the artifacts are already gone (measured:
    the report came back with no `runs` key at all, and the workflow's summary printed
    `deleted=None`).
    """
    return {
        "scope": "runs",
        "cutoff": cutoff,
        "keep_days": keep_days,
        "examined": examined,
        "deleted": deleted,
        "dry_run": dry_run,
        "skipped_incomplete": skipped_incomplete,
        "skipped_open_pr": skipped_open_pr,
        "truncated": truncated,
        "deadline_hit": deadline_hit,
        "rate_limited": rate_limited,
        "rate_limit_detail": rate_limit_detail,
        "failures": failures[:10],
        "failure_count": len(failures),
    }


# ── scope: Actions caches (the 10 GB free allowance) ─────────────────────────


def _cache_usage(repo: str, *, token: str, deadline: float | None = None) -> int:
    status, payload = _request(
        "GET", f"/repos/{repo}/actions/cache/usage", token=token, deadline=deadline
    )
    if status != 200 or not isinstance(payload, dict):
        raise Unmeasured(f"cache usage refused (HTTP {status}: {_message(payload)})")
    if "active_caches_size_in_bytes" not in payload:
        # A 200 whose field is MISSING is schema drift, not "zero bytes": folding it to 0
        # would report `under_target` and exit 0 on an unbounded cache.
        raise Unmeasured(
            f"cache usage answered 200 without `active_caches_size_in_bytes` "
            f"(keys: {sorted(payload)[:6]}) — cannot measure the bound"
        )
    value = payload["active_caches_size_in_bytes"]
    # ⛔ The KEY's presence is not a MEASUREMENT. A JSON `null` (or a proxy that serialises
    # it as "") folds to 0 through `int(x or 0)`, which reports `under_target` and exits 0
    # on an unbounded cache — the same fail-open the guard above names, reached one step
    # later. Refuse an unmeasurable VALUE exactly as an absent one, so a schema change
    # cannot turn 10 GB into a green pass.
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise Unmeasured(
            f"cache usage answered 200 with a non-integer `active_caches_size_in_bytes` "
            f"({value!r}) — a null/string is UNMEASURED, not zero bytes"
        )
    return value


def prune_caches(
    repo: str,
    *,
    token: str,
    target_bytes: int = DEFAULT_CACHE_TARGET_BYTES,
    keep_min: int = DEFAULT_CACHE_KEEP_MIN,
    keep_minutes: int = DEFAULT_CACHE_KEEP_MINUTES,
    order: str = "largest",
    apply: bool = False,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    deadline: float | None = None,
) -> dict:
    """Evict STALE caches until the repo's active bytes are under the target.

    ⛔ ORDER IS ``largest``, NOT LRU, and that is a measurement rather than a taste
    (2026-12-11, this repo): the LRU tail is a churn of per-run `pytest-lastfailed-*`
    caches ~88 KB each, so an oldest-first sweep freed **8.8 MB across 100 deletions**
    while the overage was 1.03 GB — the whole ``--cache-keep-min`` floor would have been
    spent and the repo would still be over. The bytes are carried by a handful of large
    dependency caches (`uv`/`pip`), so the byte bound is met by evicting the biggest
    STALE entries first. Staleness is the correctness gate; ordering is only the cost.

    A cache touched inside ``--cache-keep-minutes`` is never a candidate: a live job
    restoring it must not have it pulled out from under it. ``--cache-keep-min`` caps
    the number of deletions, so the sweep can never empty the repo to hit a number.
    """
    try:
        # ⛔ The clock starts BEFORE any network read. Resolving it after these two reads
        # issued them WHOLLY UNBOUNDED (no per-attempt clamp, no backoff clamp) on the one
        # path that supplies `max_seconds` instead of a `deadline` — i.e. the only path that
        # believes it is bounded is the one that was not. `prune_runs` starts its clock
        # before its first read; this now matches it.
        if deadline is None:
            deadline = _now() + max_seconds
        usage = _cache_usage(repo, token=token, deadline=deadline)
        total = _cache_count(repo, token=token, deadline=deadline)
    except DeadlineReached:
        # ⛔ Return the scope's FULL report shape, never a 3-key stub: the human render
        # indexes these fields, so a stub crashed `_emit` — and in `mirror-images.yml`
        # (which runs `--scope packages` WITHOUT `--json`) a crash in the reporting path
        # reds a job that had honoured its own bound, losing the report the bound exists
        # to preserve.
        # ⛔ `None`, never 0/True. This arm was NEVER MEASURED — the pass hit its clock
        # before the first read. Reporting `usage_bytes: 0` and `under_target: True` printed
        # "caches: usage=0 … UNDER TARGET (nothing to do)" every 30 minutes for a cache that
        # was never looked at, and `ci-storage-retention.yml`'s "cache still above its
        # target" warning is gated on `not under_target`, so it could never fire on this
        # path. Could-not-look must not render as converged.
        return {
            "scope": "caches",
            "usage_bytes": None,
            "target_bytes": target_bytes,
            "over_by_bytes": None,
            "evicted": 0,
            "freed_bytes": 0,
            "dry_run": not apply,
            "order": order,
            "keep_min": keep_min,
            "skipped": [],
            "under_target": None,
            "failures": [],
            "failure_count": 0,
            # ⛔ `None`, not 0: `total_caches` is the repo's POPULATION, not a count of
            # anything attempted, so 0 here is a measurement claim that nothing measured —
            # and an internally contradictory one (`usage_bytes: null` cannot come from 0
            # caches). `None` matches its sibling unmeasured fields (`usage_bytes`,
            # `under_target`, `over_by_bytes`). Nothing reads it today except the FLOOR
            # BLOCKED render — ⛔ and do NOT add arithmetic on it without handling `None`:
            # the `total − keep_min` in `ci-storage-retention.yml` is PROSE in a comment,
            # not code, and `None - int` would raise inside the verdict step.
            "total_caches": None,
            "candidates": 0,
            "projected_bytes": None,
            "deadline_hit": True,
            "truncated": False,
            "rate_limited": False,
            "rate_limit_detail": None,
        }
    report = {
        "scope": "caches",
        "deadline_hit": False,
        "usage_bytes": usage,
        "target_bytes": target_bytes,
        "over_by_bytes": max(0, usage - target_bytes),
        "evicted": 0,
        "freed_bytes": 0,
        "dry_run": not apply,
        "order": order,
        "keep_min": keep_min,
        "skipped": [],
        "under_target": usage <= target_bytes,
        "failures": [],
        "failure_count": 0,
        "total_caches": total,
        "candidates": 0,
        # ⛔ Set on BOTH paths. The over-target path overwrites it at the end of the
        # eviction loop; leaving it absent on the UNDER-TARGET return printed
        # `cache usage=… after=None evicted=0` in the workflow summary — and under target
        # is the steady state the drain exists to reach, so that `None` would have been
        # the operator's readout every 30 minutes forever, indistinguishable from
        # "the field did not report".
        "projected_bytes": usage,
        "truncated": False,
        "rate_limited": False,
        "rate_limit_detail": None,
    }
    if usage <= target_bytes:
        return report

    fresh_iso = (datetime.now(UTC) - timedelta(minutes=keep_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    candidates: list[dict] = []
    for page in range(1, 11):  # bounded enumeration: 1,000 caches is 4x this repo
        status, payload = _request(
            "GET",
            f"/repos/{repo}/actions/caches?per_page=100&sort=last_accessed_at"
            f"&direction=asc&page={page}",
            token=token,
            deadline=deadline,
        )
        if status != 200 or not isinstance(payload, dict):
            raise Unmeasured(
                f"cache listing refused (HTTP {status}: {_message(payload)}) at page {page}",
                dict(report),
            )
        # Same refusal as the runs listing: a 200 without `actions_caches` is schema
        # drift, not "no caches to evict" — folded to [] it reports an under-target
        # cache and exits 0 on an unreadable one.
        if "actions_caches" not in payload:
            raise Unmeasured(
                f"cache listing answered 200 without `actions_caches` at page {page} "
                f"(keys: {sorted(payload)[:6]}) — cannot tell converged from unreadable",
                dict(report),
            )
        entries = payload.get("actions_caches") or []
        if not entries:
            break
        for entry in entries:
            accessed = str(entry.get("last_accessed_at") or entry.get("created_at") or "")
            if accessed >= fresh_iso:
                report["skipped"].append(
                    {"key": entry.get("key"), "reason": f"recently-used (< {keep_minutes} min)"}
                )
                continue
            candidates.append(entry)
        if len(entries) < 100:
            break

    if order == "largest":
        candidates.sort(key=lambda e: int(e.get("size_in_bytes") or 0), reverse=True)
    report["candidates"] = len(candidates)

    max_evict = max(0, total - keep_min)
    # A repo holding fewer caches than the floor is over target with nothing it may
    # evict. Say so rather than reporting a clean pass with bytes unchanged.
    report["floor_blocked"] = bool(max_evict == 0)
    projected = usage
    # ⛔ The bound counts ATTEMPTS, not successes. With `deleted` alone a refusal storm
    # never advances it: every row fails, `page_deletes` stays 0, the window advances and
    # the pass walks all 30 pages — measured 3,000 DELETE attempts against a
    # `--max-deletes 400` (7.5x the cap) and a documented 1,000 requests/hour budget.
    # At the shipped 1 s pacing that is ~50 min, past `timeout-minutes: 30`, so the tick is
    # cancelled BEFORE `prune-report.json` is written and the verdict step never runs — an
    # outage producing no report at all, plus starvation of every peer on `github.token`.
    # A transient refusal now costs one slot out of the cap and is reported.
    for candidate in candidates:
        # ⛔ The clock, on this scope too: a retried refusal class makes an attempt cost
        # several requests and its backoff, so the count alone cannot keep the pass inside
        # the job's `timeout-minutes` — and a killed pass writes no report.
        if _now() >= deadline:
            report["deadline_hit"] = True
            break
        if projected <= target_bytes or report["evicted"] >= max_evict:
            break
        if report["evicted"] + len(report["failures"]) >= max_evict:
            # Same reasoning as the runs cap: `projected` never decreases and `evicted`
            # never rises on a refusal, so successes alone cannot bound the loop.
            break
        size = int(candidate.get("size_in_bytes") or 0)
        if apply:
            _pace(deadline)
            try:
                rc, body = _request(
                    "DELETE",
                    f"/repos/{repo}/actions/caches/{candidate.get('id')}",
                    token=token,
                    deadline=deadline,
                )
            except DeadlineReached:
                report["deadline_hit"] = True
                break
            if rc not in (200, 204, 404):
                if _is_rate_limit(rc, body):
                    report["rate_limited"] = True
                    report["truncated"] = True
                    report["rate_limit_detail"] = f"HTTP {rc}: {_message(body)}"
                    break
                report["failures"].append(
                    {"key": candidate.get("key"), "status": rc, "message": _message(body)}
                )
                continue
        report["evicted"] += 1
        report["freed_bytes"] += size
        projected -= size
    report["projected_bytes"] = projected
    report["failure_count"] = len(report["failures"])
    report["failures"] = report["failures"][:10]
    report["skipped"] = report["skipped"][:10]
    return report


def _cache_count(repo: str, *, token: str, deadline: float | None = None) -> int:
    """The active-cache COUNT, from the same usage payload the byte figure came from.

    ⛔ A refusal RAISES, and folding it to ``0`` was a measured defect: the count sets
    the ``--cache-keep-min`` floor, so 0 makes ``max_evict == 0`` and the sweep becomes
    a no-op that still exits 0 — "over by 2 GiB, evicted 0, freed 0, success". The byte
    figure and the count come from ONE payload, so a second read failing is a real
    read failure, not a refinement.
    """
    status, payload = _request(
        "GET", f"/repos/{repo}/actions/cache/usage", token=token, deadline=deadline
    )
    if status != 200 or not isinstance(payload, dict):
        raise Unmeasured(f"cache usage/count refused (HTTP {status}: {_message(payload)})")
    if "active_caches_count" not in payload:
        raise Unmeasured(
            f"cache usage answered 200 without `active_caches_count` "
            f"(keys: {sorted(payload)[:6]}) — the eviction floor cannot be applied"
        )
    count = payload["active_caches_count"]
    # Same rule one guard up: a `null` count folds to 0 and the eviction floor (`keep_min`)
    # is then applied against a population of zero.
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise Unmeasured(
            f"cache usage answered 200 with a non-integer `active_caches_count` "
            f"({count!r}) — a null/string cannot apply the eviction floor"
        )
    return count


# ── scope: GHCR package versions ─────────────────────────────────────────────


def prune_packages(
    repo: str,
    *,
    token: str,
    packages: list[str],
    keep: int = DEFAULT_PACKAGE_KEEP,
    apply: bool = False,
    deadline: float | None = None,
) -> dict:
    """Keep the newest ``keep`` container versions per package, plus protected tags."""
    owner, namespace = _package_namespace(repo, token=token, deadline=deadline)
    report: dict = {
        "scope": "packages",
        "keep": keep,
        "deadline_hit": False,
        "truncated": False,
        "rate_limited": False,
        "rate_limit_detail": None,
        "packages": [],
        "deleted": 0,
        "dry_run": not apply,
        "failures": [],
        "failure_count": 0,
    }
    failures: list[dict] = []
    for name in packages:
        # The clock, on this scope too: the other two bound themselves and this one — the
        # only scope with NO per-run cap — would otherwise be the one that outlives the
        # job timeout and loses the report.
        if deadline is not None and _now() >= deadline:
            report["deadline_hit"] = True
            break
        # ⛔ PAGINATED, like the two sibling scopes (caches `range(1, 11)`, runs
        # `page += 1`). A single `per_page=100` page reports ITS OWN LENGTH as the
        # package's population, so a package past 100 versions would be pruned from page 1
        # only while the report published `versions=100` — a capped count that reads as
        # the whole set, with nothing in the report, summary or exit code saying the tail
        # was never read. That is the accumulation this scope exists to drain (a year of a
        # daily-moving `latest` is exactly the shape that reaches it). The enumeration
        # stays bounded, and hitting the bound is REPORTED (`truncated`), not silently
        # applied. Each page is checked against the pass deadline for the same reason the
        # scope-level check above exists.
        versions: list = []
        pkg_truncated = False
        for page in range(1, 51):  # 5,000 versions is ~4x a year of daily mirror runs
            if deadline is not None and _now() >= deadline:
                report["deadline_hit"] = True
                break
            try:
                status, payload = _request(
                    "GET",
                    f"/{namespace}/{owner}/packages/container/{name}/versions"
                    f"?per_page=100&page={page}",
                    token=token,
                    deadline=deadline,
                )
            except DeadlineReached:
                # Bound hit between pages: keep what this scope already did (earlier
                # packages may have deleted versions) and say the enumeration stopped.
                report["deadline_hit"] = True
                break
            if status != 200 or not isinstance(payload, list):
                # ⛔ 404 IS NOT PROOF OF ABSENCE. GitHub answers 404 — not 403 — for a
                # package the credential cannot SEE, so folding it to "absent" would
                # report a clean GHCR pass while pruning nothing (the fail-open this tool
                # refuses). A readable package with no versions answers 200 [].
                # A refusal on a LATER page is the same refusal: a partial enumeration
                # would delete against a set this run cannot certify it has read whole.
                raise Unmeasured(
                    f"package {name} versions refused (HTTP {status}: "
                    f"{_message(payload)}) at page {page} — 404 here means the credential "
                    "cannot SEE it as readily as it means it does not exist; this scope "
                    "needs read:packages, which a repo GITHUB_TOKEN normally has only "
                    "for repo-linked packages",
                    # ⛔ FOLD THE COUNTERS FIRST. `report` only gains `failures`/
                    # `failure_count` after the whole package loop, so a bare `dict(report)`
                    # here carried `failure_count: 0` over refusals an EARLIER package had
                    # already accumulated — and `main` derives the exit code from it, so a
                    # later unreadable package downgraded exit 1 (a refused delete, red) to
                    # exit 3 (unmeasured, a warning). `Unmeasured`'s own contract is that the
                    # report carries what the scope ACCUMULATED before it was refused.
                    {
                        **report,
                        "failures": failures[:10],
                        "failure_count": len(failures),
                    },
                )
            versions.extend(payload)
            if len(payload) < 100:
                break
        else:
            # A FULL last page at the bound means the population continues past it.
            pkg_truncated = True
            report["truncated"] = True
        if report.get("deadline_hit"):
            break
        ordered = sorted(versions, key=lambda v: str(v.get("created_at") or ""), reverse=True)
        entry = {
            "package": name,
            "versions": len(ordered),
            # PER PACKAGE: a shared report-level flag would mark every later package as
            # truncated because an earlier one reached the bound.
            "truncated": pkg_truncated,
            "deleted": 0,
            "kept": [],
            "would_delete": [],
            "failure_count": 0,
        }
        pkg_deadline = False
        pkg_rate_limited = False
        for index, version in enumerate(ordered):
            # ⛔ Per VERSION, not per package. This is the only scope with no delete cap,
            # so the clock is its only bound; checked once per package it overshot the
            # bound by ~1 s per remaining version, reported `deadline_hit: False` while
            # doing it, and fabricated one refused-delete per remaining version.
            if deadline is not None and _now() >= deadline:
                report["deadline_hit"] = True
                pkg_deadline = True
                break
            vid = version.get("id")
            # The container metadata returns tags as PLAIN STRINGS; treat any other
            # shape as a tag object so a schema change cannot crash the sweep.
            raw_tags = (version.get("metadata", {}) or {}).get("container", {}).get(
                "tags", []
            ) or []
            tags = [t if isinstance(t, str) else str(t.get("name") or "") for t in raw_tags]
            protected = _protected_tags(tags)
            if index < keep or protected:
                entry["kept"].append({"id": vid, "tags": tags[:4]})
                continue
            if not apply:
                entry["would_delete"].append({"id": vid, "tags": tags[:4]})
                entry["deleted"] += 1
                continue
            _pace(deadline)
            try:
                rc, body = _request(
                    "DELETE",
                    f"/{namespace}/{owner}/packages/container/{name}/versions/{vid}",
                    token=token,
                    deadline=deadline,
                )
            except DeadlineReached:
                report["deadline_hit"] = True
                pkg_deadline = True
                break
            if rc in (204, 200, 404):
                entry["deleted"] += 1
            elif _is_rate_limit(rc, body):
                report["rate_limited"] = True
                report["truncated"] = True
                report["rate_limit_detail"] = f"HTTP {rc}: {_message(body)}"
                pkg_rate_limited = True
                break
            else:
                entry["failure_count"] += 1
                failures.append(
                    {"package": name, "version": vid, "status": rc, "message": _message(body)}
                )
        entry["would_delete"] = entry["would_delete"][:20]
        # ⛔ PRODUCE the field the render reads. `_emit` printed `status={entry.get("status",
        # "ok")}` while NOTHING wrote `status`, so that default was unconditional: a package
        # whose every DELETE was refused still summarised as `status=ok`, in the two shipped
        # callers that quote this line into the step summary without `--json`. Ordered by
        # what an operator needs first: the clock cut the package short, its deletes were
        # refused, its list was cut at the enumeration bound, or it completed.
        if pkg_deadline:
            entry["status"] = "deadline"
        elif entry["failure_count"] > 0:
            entry["status"] = f"failed({entry['failure_count']})"
        elif pkg_rate_limited:
            entry["status"] = "rate_limited"
        elif pkg_truncated:
            entry["status"] = "truncated"
        else:
            entry["status"] = "ok"
        report["packages"].append(entry)
        report["deleted"] += entry["deleted"]
        if report["rate_limited"]:
            break
    report["failures"] = failures[:10]
    report["failure_count"] = len(failures)
    return report


def _package_namespace(repo: str, *, token: str, deadline: float | None = None) -> tuple[str, str]:
    """``(owner, "users"|"orgs")`` — the two package namespaces are different endpoints.

    A user-owned repository (this one) publishes under ``/users/<owner>/…``; an
    organisation-owned one under ``/orgs/<org>/…``, where the user path 404s. The owner
    type is read from the repository, not guessed, and an unreadable repository falls
    back to ``users`` with the caller's report naming the failure to prune anyway.
    """
    owner = repo.split("/")[0]
    status, payload = _request("GET", f"/repos/{repo}", token=token, deadline=deadline)
    if status == 200 and isinstance(payload, dict):
        kind = str((payload.get("owner") or {}).get("type") or "")
        if kind == "Organization":
            return owner, "orgs"
    return owner, "users"


#: Tags a release depends on: semver, ``latest``, and the ``release/v*`` line's tags.
#: ⛔ Untagged DIGESTS are what accumulates on every mirror run, so the protected set is
#: deliberately narrow — a tag this tool does not recognise is deletable, and the newest
#: ``--package-keep`` versions are always kept regardless.
_PROTECTED_TAG = re.compile(r"^(latest|v?\d+\.\d+(\.\d+)?(-[\w.]+)?|release-.*)$")


def _protected_tags(tags: list[str]) -> bool:
    return any(_PROTECTED_TAG.match(t or "") for t in tags)


# ── entry point ──────────────────────────────────────────────────────────────


def _emit(report: dict) -> None:
    # ⛔ `.get()` throughout: this is the REPORTING path, and it must never crash on a
    # shape it did not construct. A scope that returned a partial report (an enumeration
    # bound, a backstop stub) raised KeyError here — and `mirror-images.yml` runs the
    # packages scope WITHOUT `--json`, so a crash in reporting reddED a job that had
    # honoured its own bound, losing the report the bound exists to preserve.
    runs = report.get("runs")
    if runs:
        verb = "would delete" if runs.get("dry_run") else "deleted"
        print(
            f"runs:    cutoff={runs.get('cutoff')} keep_days={runs.get('keep_days')} "
            f"examined={runs.get('examined')} {verb}={runs.get('deleted')} "
            f"skipped-incomplete={runs.get('skipped_incomplete')}"
            f"{' TRUNCATED (re-run)' if runs.get('truncated') else ''}"
            f"{' RATE LIMITED (re-run)' if runs.get('rate_limited') else ''}"
            f"{' DEADLINE hit' if runs.get('deadline_hit') else ''}"
        )
    caches = report.get("caches")
    if caches:
        print(
            f"caches:  usage={caches.get('usage_bytes')} target={caches.get('target_bytes')} "
            f"over={caches.get('over_by_bytes')} "
            f"{'would evict' if caches.get('dry_run') else 'evicted'}={caches.get('evicted')} "
            f"freed={caches.get('freed_bytes')}"
            f"{' UNDER TARGET (nothing to do)' if caches.get('under_target') else ''}"
            f"{' RATE LIMITED (re-run)' if caches.get('rate_limited') else ''}"
            f"{' DEADLINE hit' if caches.get('deadline_hit') else ''}"
        )
        # ⛔ `floor_blocked` is a state an operator has to be TOLD about, not one the report
        # may merely carry. `floor_blocked` is `max(0, total - keep_min) == 0`, i.e. the repo
        # holds no MORE caches than the floor — over target with nothing it is allowed to
        # evict, so `evicted=0` on a blocked sweep read identically to a sweep with nothing to
        # do. The flag was previously read by NOBODY (not this render, not `main`, not the
        # workflow, not a test) while the comment beside it promised to "say so rather than
        # reporting a clean pass".
        # ⛔ The FIRST version of this line advised `raise --cache-keep-min` — which RAISES the
        # floor, keeps `total - keep_min` at 0 and makes the block permanent. It also named
        # freshness as a cause, which cannot set this flag (`total > keep_min` with every
        # entry fresh still leaves `max_evict > 0`). Name the real cause and the real lever.
        if caches.get("floor_blocked"):
            print(
                f"caches:  FLOOR BLOCKED — over target, but only "
                f"{caches.get('total_caches')} caches exist and "
                f"--cache-keep-min={caches.get('keep_min')} leaves nothing evictable; "
                "LOWER --cache-keep-min (raising it makes the block permanent)"
            )
    packages = report.get("packages")
    if packages:
        for entry in packages.get("packages") or []:
            print(
                f"package: {entry['package']} versions={entry.get('versions', 0)}"
                f"{' TRUNCATED (re-run)' if entry.get('truncated') else ''} "
                f"{' RATE LIMITED (re-run)' if entry.get('status') == 'rate_limited' else ''}"
                f"{'would delete' if packages.get('dry_run') else 'deleted'}"
                f"={entry.get('deleted', 0)} status={entry.get('status') or 'UNKNOWN'}"
            )
        # Scope-level summary. The `not any(...)` guard this used to carry made it
        # UNREACHABLE: a package can only reach the enumeration bound by completing page
        # 50, which means its own entry exists and carries `truncated=True`, so `any()`
        # was always true — a backstop that could never fire, over a flag that (before it
        # became per-package) was also wrong for every later package. Printed
        # unconditionally when the scope truncated, because it is the line a workflow
        # summary quotes. ⛔ NOT when the CLOCK is what stopped it: `main`'s deadline stub
        # also carries `truncated`, and naming the page bound there sends an operator
        # looking for a tail that was never the reason.
        if packages.get("truncated") and not packages.get("deadline_hit"):
            print("package: enumeration TRUNCATED at the page bound (re-run)")
        if packages.get("rate_limited"):
            print(f"package: RATE LIMITED (re-run) — {packages.get('rate_limit_detail')}")
        if packages.get("deadline_hit"):
            print("package: DEADLINE hit — pass returned early with its report")


def _emit_diagnostics(report: dict) -> None:
    """Failure/unmeasured details to stderr — also under --json, job logs are where
    an operator looks first (stdout stays pure JSON for the caller that parses it)."""
    for scope in ("runs", "caches", "packages"):
        body = report.get(scope) or {}
        if not isinstance(body, dict):
            continue
        for failure in (body.get("failures") or [])[:5]:
            if not isinstance(failure, dict):
                continue
            ident = failure.get("run")
            if ident is None:
                ident = failure.get("key")
            if "version" in failure:
                pkg = failure.get("package")
                ident = f"{pkg}:{failure.get('version')}" if pkg else failure.get("version")
            print(
                f"FAILED {scope} {ident}: HTTP {failure.get('status')}: {failure.get('message')}",
                file=sys.stderr,
            )
    for scope, body in (report.get("unmeasured") or {}).items():
        print(f"UNMEASURED {scope}: {body}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reclaim GitHub Actions artifacts/logs, caches and GHCR versions "
        "(#15851). Dry run unless --apply.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--repo", default=None, help="owner/name or a checkout path")
    parser.add_argument(
        "--scope",
        action="append",
        default=[],
        choices=["runs", "caches", "packages"],
        help=(
            "repeatable; default: runs + caches. `packages` is NEVER in the default — "
            "it needs --package, so a plan without it has not asked GHCR anything"
        ),
    )
    parser.add_argument(
        "--apply", action="store_true", help="actually delete (default: report only)"
    )
    parser.add_argument("--run-keep-days", type=float, default=DEFAULT_RUN_KEEP_DAYS)
    parser.add_argument("--max-deletes", type=int, default=DEFAULT_MAX_DELETES)
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=DEFAULT_MAX_SECONDS,
        help=(
            "wall-clock bound for one pass (default 1200s, under the job's 30-minute "
            "timeout). A pass that is KILLED at the timeout writes no report, losing the "
            "counters the design exists to keep; hitting this bound RETURNS one with "
            "truncated/deadline_hit set instead."
        ),
    )
    parser.add_argument("--cache-target-bytes", type=int, default=DEFAULT_CACHE_TARGET_BYTES)
    parser.add_argument("--cache-keep-min", type=int, default=DEFAULT_CACHE_KEEP_MIN)
    parser.add_argument("--cache-keep-minutes", type=int, default=DEFAULT_CACHE_KEEP_MINUTES)
    parser.add_argument(
        "--cache-order",
        choices=["largest", "lru"],
        default="largest",
        help="eviction order among STALE caches (default largest: the byte "
        "bound is met with the fewest deletions)",
    )
    parser.add_argument(
        "--package",
        action="append",
        default=[],
        help="GHCR package name (repeatable) for --scope packages",
    )
    parser.add_argument("--package-keep", type=int, default=DEFAULT_PACKAGE_KEEP)
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    args = parser.parse_args(argv)

    scopes = args.scope or ["runs", "caches"]
    # ⛔ Bounded, because both are free-text `workflow_dispatch` inputs and both fail
    # SILENTLY when nonsense is passed. `--max-deletes 0` makes `while deleted <
    # max_deletes` false on entry: exit 0, `truncated: False`, and the summary reports
    # `storage retention: complete` having drained nothing — an operator who reads "plan
    # only" as `max_deletes: 0` instead of `apply: false` gets a permanent no-op that is
    # indistinguishable from convergence. A NEGATIVE `--run-keep-days` puts the cutoff in
    # the FUTURE, so the drain targets same-day completed runs (main's post-merge runs)
    # with an irreversible delete. `parser.error` exits 2, which the workflow already
    # reds by design — the typo is loud rather than silent.
    if args.max_deletes < 1:
        parser.error(
            "--max-deletes must be >= 1 (omit --apply / set `apply: false` to plan; "
            "0 makes the sweep a silent no-op that still reports `complete`)"
        )
    if args.run_keep_days <= 0:
        parser.error(
            "--run-keep-days must be > 0 (a non-positive value puts the cutoff in the "
            "future and would delete same-day completed runs)"
        )
    # `deadline_hit` set and NOTHING examined — and the pass still exits 0, which the
    # workflow maps to `storage retention: complete`. A value typed at an operator's shell
    # — ⛔ NOT a dispatch input: `ci-storage-retention.yml` declares only `apply`,
    # `max_deletes` and `run_keep_days`, and `grep -rn max-seconds .github/workflows/`
    # finds prose only — is then a permanent no-op indistinguishable from convergence.
    if args.max_seconds <= 0:
        parser.error(
            "--max-seconds must be > 0 (0 makes every scope return immediately with "
            "deadline_hit set and still exit 0 — a permanent no-op that reads as "
            "convergence)"
        )
    # ⛔ The SAME class as the two above, on the two retention floors beside them — and here
    # a non-positive value does not merely disable the sweep, it INVERTS it.
    # `--package-keep 0` makes `index < keep` false for every version, so only the protected
    # TAGS survive: every untagged digest, the newest included, becomes a delete candidate.
    # `--cache-keep-min -1` turns `max(0, total - keep_min)` into `total + 1`, so the floor the
    # module docstring promises ("the sweep can never empty the repo") is gone and
    # `floor_blocked` can never be true. Both are irreversible deletes behind a one-character
    # typo, which is the argument `--run-keep-days` already gets.
    if args.package_keep < 1:
        parser.error(
            "--package-keep must be >= 1 (0 or less removes the newest-N floor, so every "
            "UNTAGGED version — the newest digest included — becomes a delete candidate)"
        )
    # ⛔ `< 1`, not `< 0`. The reasons below are one value away from the bound at 0:
    # `--cache-keep-min 0` makes `max_evict = max(0, total - 0) == total`, i.e. the WHOLE
    # population is evictable — which falsifies `prune_caches`'s own promise that the floor
    # means "the sweep can never empty the repo to hit a number"; and
    # `--cache-keep-minutes 0` sets `fresh_iso = now`, so every cache whose last access is a
    # second old is stale, including one a live job just restored. A 0 is the natural typo
    # for `--cache-keep-min 1`, so the guard has to cover it.
    if args.cache_keep_min < 1:
        parser.error(
            "--cache-keep-min must be >= 1 (0 removes the floor, making `total - keep_min` "
            "the whole population and the sweep able to empty the repo)"
        )
    if args.cache_keep_minutes < 1:
        parser.error(
            "--cache-keep-minutes must be >= 1 (0 marks every cache older than a second "
            "stale, including one a live job is restoring right now)"
        )
    if "packages" in scopes and not args.package:
        # A package list is never guessed: this repo publishes two images from two
        # workflows, and a guess would either miss them or reach into another team's.
        parser.error("--scope packages needs at least one --package NAME")
    repo = _repo_slug(args.repo)
    token = _token()

    report: dict = {"repo": repo, "dry_run": not args.apply, "scopes": scopes, "unmeasured": {}}
    exit_code = 0
    # ⛔ ONE deadline for the PASS, not one per scope: `--scope runs --scope caches` is
    # what the workflow runs, so a per-scope budget made the shipped bound 2x the flag and
    # 2400 s against a 1800 s job timeout.
    deadline = _now() + args.max_seconds
    for scope in scopes:
        try:
            if scope == "runs":
                report["runs"] = prune_runs(
                    repo,
                    token=token,
                    keep_days=args.run_keep_days,
                    max_deletes=args.max_deletes,
                    apply=args.apply,
                    deadline=deadline,
                )
            elif scope == "caches":
                report["caches"] = prune_caches(
                    repo,
                    token=token,
                    target_bytes=args.cache_target_bytes,
                    keep_min=args.cache_keep_min,
                    keep_minutes=args.cache_keep_minutes,
                    order=args.cache_order,
                    apply=args.apply,
                    deadline=deadline,
                )
            else:
                report["packages"] = prune_packages(
                    repo,
                    token=token,
                    packages=args.package,
                    keep=args.package_keep,
                    apply=args.apply,
                    deadline=deadline,
                )
        except DeadlineReached:
            # A scope that ran out of wall clock is TRUNCATED. Reporting it as a failure
            # (exit 1) or as unmeasured (exit 3) would tell an operator the API refused
            # something it was never asked for.
            report["deadline_hit"] = True
            report[scope] = {
                "scope": scope,
                "deadline_hit": True,
                "truncated": True,
                "dry_run": not args.apply,
            }
            continue
        except Unmeasured as exc:
            report["unmeasured"][scope] = str(exc)
            if exc.report:
                # Keep what the scope did before it was refused (see Unmeasured).
                report[scope] = {**exc.report, "unmeasured": str(exc)}
            exit_code = 3

    failures = sum(
        int((report.get(s) or {}).get("failure_count") or 0) for s in ("runs", "caches", "packages")
    )
    report["failure_count"] = failures
    if failures:
        exit_code = 1

    if failures or report.get("unmeasured"):
        _emit_diagnostics(report)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _emit(report)
        if failures:
            print(f"FAILED: {failures} delete(s) were refused by the API", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
