"""#15851 — the CI STORAGE levers, at the grain that matters.

`daniel-ospina/tortoise` is a PUBLIC repo, so standard hosted minutes report `0.0`
billable and the payer is **storage**: artifacts (`$0.25/GB-month` over 500 MB), the
Actions cache (over the 10 GB free allowance), and GHCR packages. Measured 2026-12-10:
**350,349 active artifacts** and **10.54 GB of cache**. The cause was not a decision that
was ignored — it was that NOTHING DECLARED ONE: eighteen `actions/upload-artifact@v4`
steps omitted `retention-days`, so the platform default (the repo ceiling, 90 days)
applied to every shard log of every run.

Two halves, and both have to hold or the bill comes back:

1. **The DECLARATION** — every upload step carries an explicit short window. That is a
   property of the TRUNK, so it is asserted across every workflow file rather than on the
   steps that happened to exist when this landed. A new `upload-artifact` step with no
   `retention-days` FAILS here, which is the point: the drift is invisible in review.
2. **The DRAIN** — `tools/ci_storage_prune.py`, whose risk surface is the opposite of the
   declaration's: it MUTATES. The three properties that make it safe are exactly what a
   refactor would quietly break, so they are pinned:
   - a run that is not `completed` is never deleted (deleting it CANCELS live CI);
   - the default is a plan, and `--apply` is the only arming flag;
   - an UNMEASURED scope exits **3** rather than 0 — "could not look" is not "clean"
     (2 is argparse's own usage code and is never a verdict).

What is deliberately NOT pinned: the exact cron minute, the report's prose, and how many
pages the sweep walks. Those are design, not output.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import json  # noqa: E402
from datetime import UTC  # noqa: E402  (sys.path first — the repo's tools/ import pattern)

from tools import ci_storage_prune as P  # noqa: E402

WORKFLOWS = ROOT / ".github" / "workflows"
RETENTION_WORKFLOW = WORKFLOWS / "ci-storage-retention.yml"


def _upload_steps() -> list[tuple[str, dict]]:
    """Every `actions/upload-artifact` step in every workflow, with its file name."""
    found: list[tuple[str, dict]] = []
    paths = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
    for path in paths:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job in (doc.get("jobs") or {}).values():
            for step in (job or {}).get("steps") or []:
                if str(step.get("uses") or "").startswith("actions/upload-artifact"):
                    found.append((path.name, step))
    return found


# ── 1. the declaration ───────────────────────────────────────────────────────


class TestEveryUploadDeclaresAWindow:
    def test_no_upload_step_falls_back_to_the_repo_default(self):
        """The 90-day default is what built 350k artifacts; it must be unreachable by
        omission, not merely unused by the steps that existed on 2026-12-11."""
        steps = _upload_steps()
        assert len(steps) >= 15, f"expected the whole population, found {len(steps)}"
        missing = [
            (wf, step.get("with", {}).get("name"))
            for wf, step in steps
            if "retention-days" not in (step.get("with") or {})
        ]
        assert not missing, (
            "these upload-artifact steps omit `retention-days`, so they inherit the "
            f"repo-level 90-day default: {missing}. Declare a short window (≤ 7 days) "
            "and say in the step which consumer needs it (#15851)."
        )

    def test_every_window_is_short(self):
        """A window longer than a week is the billing defect, whatever the step is for.

        The ONE thing that could justify more is a cross-run consumer; `testdb-canary-
        streak` is exactly that case and 7 days is already ~5 orders of magnitude more
        headroom than its walk needs on an active repo, so the ceiling stays 7."""
        too_long = [
            (
                wf,
                (step.get("with") or {}).get("name"),
                (step.get("with") or {}).get("retention-days"),
            )
            for wf, step in _upload_steps()
            if int((step.get("with") or {}).get("retention-days") or 0) > 7
        ]
        assert not too_long, f"retention window above 7 days: {too_long}"

    def test_the_green_shard_logs_are_still_uploaded(self):
        """⛔ The seductive wrong fix is `if: failure()` on the shard logs. It would
        silently starve `ci-timing.yml`, which samples a GREEN run to recover per-FILE
        durations — and the weekly measurement would then have nothing to read.

        Iterates the POPULATION, never a dict keyed on the workflow file. Keyed that
        way the 18 upload steps collapse to 6 (one surviving step per workflow), so
        this test inspected 1 of the 8 shard-log steps and could not fail on the other
        7 — flipping the primary fast-matrix upload in `python-ci.yml` to `if:
        failure()` left it green. The floor is what makes a dropped or renamed step
        visible instead of silently shrinking the population.
        """
        shard = [
            (workflow, step)
            for workflow, step in _upload_steps()
            if str((step.get("with") or {}).get("name") or "").startswith("pytest-log-")
        ]
        assert len(shard) >= 8, (
            f"expected the whole shard-log population, found {len(shard)} — a shrunken "
            "list is exactly how this test went vacuous before"
        )
        for workflow, step in shard:
            condition = str(step.get("if") or "")
            assert "failure()" not in condition, (
                f"{workflow}: a shard log upload became failure-only — ci-timing "
                "consumes GREEN shard logs for per-file durations "
                "(docs/ops/ci-storage-retention.md §2)"
            )


# ── 2. the drain's workflow ──────────────────────────────────────────────────


class TestTheDrainIsScheduledAndCannotMintWhatItDeletes:
    def _doc(self) -> dict:
        return yaml.safe_load(RETENTION_WORKFLOW.read_text(encoding="utf-8"))

    def test_it_is_scheduled_and_dispatchable_but_never_on_a_pr(self):
        triggers = self._doc()[True]  # `on:` parses as the boolean True under YAML 1.1
        assert set(triggers) == {"schedule", "workflow_dispatch"}, (
            "the sweep MUTATES run history, so it must never fire on push/PR"
        )
        assert triggers["schedule"], "a sweep that only runs by hand is not a sweep"

    def test_it_holds_only_the_scope_it_needs(self):
        perms = self._doc()["permissions"]
        assert perms.get("actions") == "write", "DELETE /actions/runs needs actions: write"
        assert perms.get("contents") == "read", "a storage sweep has no business writing contents"
        # ⛔ Not "only the two keys present are right" — `_open_pull_request_heads` makes
        # `GET /repos/{repo}/pulls` the drain's FIRST call, and an explicit `permissions:`
        # key sets every unlisted scope to `none`. Absent that grant the read is refused,
        # which skips the whole run drain while the cache half keeps working: the primary
        # lever becomes a no-op behind one ::warning::, and no assertion here noticed.
        assert perms.get("pull-requests") == "read", (
            "GET /pulls builds the open-PR protection set before any delete — without "
            "`pull-requests: read` the entire run drain is skipped on every tick"
        )

    def test_it_never_uploads_an_artifact_of_its_own(self):
        """A retention sweep that mints a 90-day artifact per run is the defect it exists
        to fix — its report is the job SUMMARY, which is part of the run record."""
        for job in (self._doc().get("jobs") or {}).values():
            for step in job.get("steps") or []:
                assert "upload-artifact" not in str(step.get("uses") or ""), (
                    "the retention sweep uploads an artifact"
                )

    def test_the_report_is_JSON_because_the_next_step_PARSES_it(self, gateway, monkeypatch):
        """The shipped defect this pins: the sweep wrote its human render into
        `prune-report.json` while the verdict step did `json.loads`, so every run was red
        AFTER deleting (and the summary numbers never rendered). An inter-step format
        contract has to be asserted somewhere, or a one-word change silently re-breaks it.
        """
        doc = self._doc()
        steps = doc["jobs"]["prune"]["steps"]
        prune = next(s for s in steps if "ci_storage_prune" in str(s.get("run") or ""))
        command = prune["run"]
        assert "--json" in command, (
            "the sweep's stdout is piped to prune-report.json and the verdict step parses "
            "it as JSON — without --json it is the human render and the parse throws"
        )
        # ...and prove the flag produces what the next step PARSES, through the same
        # `main()` the workflow calls. An earlier arm spawned the tool with NO credential,
        # so `_token()` exited before any output and the assertion could never run — a
        # test that cannot fail.
        import contextlib
        import io
        import json as _json

        monkeypatch.setattr(
            P,
            "_request",
            gateway(
                {
                    ("GET", "/actions/runs"): (
                        200,
                        {
                            "workflow_runs": [
                                {
                                    "id": 7,
                                    "status": "completed",
                                    "created_at": "2026-01-01T00:00:00Z",
                                    "head_sha": "sha-not-a-pr",
                                }
                            ]
                        },
                    ),
                    ("DELETE", "/actions/runs/"): (204, {}),
                }
            ),
        )
        monkeypatch.setenv("GH_TOKEN", "t")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            rc = P.main(["--repo", "o/r", "--scope", "runs", "--json"])
        assert rc == 0
        parsed = _json.loads(buffer.getvalue())
        assert parsed["runs"]["deleted"] == 1 and parsed["runs"]["dry_run"] is True, (
            "the JSON the verdict step parses must carry the counters it reports on"
        )

    def test_the_case_arms_match_the_tools_exit_contract(self):
        """The inter-file join that shipped broken: the tool returns `3` for UNMEASURED
        while argparse owns `2`, and the workflow's `case` had them swapped — so a refusal
        to look REDDED the tick while a usage error (a renamed flag) GREWENED it. Each
        file pins its own side; only this pins that they AGREE."""
        body = RETENTION_WORKFLOW.read_text(encoding="utf-8")
        assert re.search(r'^\s*3\)\s*echo "::warning::', body, re.MULTILINE), (
            "the workflow must map exit 3 (UNMEASURED) to a ::warning:: — an inverted "
            "arm reds every tick on a credential the job cannot mint"
        )
        assert not re.search(r'^\s*2\)\s*echo "::warning::', body, re.MULTILINE), (
            "exit 2 is argparse's usage code and must not be greened"
        )

    def test_a_SCHEDULED_tick_arms_the_sweep(self):
        """A scheduled event carries NO `inputs`, so `${{ inputs.apply }}` alone is false
        on every scheduled run — a permanent dry run that reports a plan as if it were a
        result. The schedule arm is the thing that makes the cron a drain at all, so it is
        asserted rather than assumed (nothing else in the suite would notice its removal).
        """
        steps = self._doc()["jobs"]["prune"]["steps"]
        prune = next(s for s in steps if "ci_storage_prune" in str(s.get("run") or ""))
        apply_expr = str((prune.get("env") or {}).get("APPLY") or "")
        assert "github.event_name == 'schedule'" in apply_expr, (
            "the sweep must be armed on `schedule`, not only by a dispatch input"
        )
        assert "--apply" in prune["run"]

    def test_the_report_path_is_the_one_the_verdict_step_PARSES(self):
        """The workflow WRITES `prune-report.json` and the verdict step READS it. This is
        the one cross-step PATH contract left as a text assertion, because a workflow is
        not executable: if one side is renamed and not the other, the verdict step parses
        a missing file and the run is red AFTER the deletions. (The ARMED flag is asserted
        structurally by `test_a_SCHEDULED_tick_arms_the_sweep` above, and the tool's exit
        codes behaviourally by `TestExitCodes` — those are deliberately NOT re-pinned as
        source text here, because a legitimate rename would red them with no behaviour
        change.)
        """
        body = RETENTION_WORKFLOW.read_text(encoding="utf-8")
        assert body.count("prune-report.json") >= 2, (
            "the sweep must write prune-report.json AND the verdict step must parse that "
            "same path — exit 0 with an EMPTY report is the fail-open this closes"
        )


class TestTheSafetySuiteActuallyRuns:
    def test_a_tool_only_diff_selects_this_suite(self):
        """`tools/` is in NON_PYTHON_PREFIXES, so before #15851 a diff touching only the
        prune tool selected NO surface at all and none of these safety pins ran — the
        fail-open direction for the one tool that decides what gets deleted. Same class as
        `tools/reap_empty_test_graphs.py` (#1349/#3332/#3616)."""
        from tools import ci_selection

        manifest = ci_selection.load_manifest()
        selection = ci_selection.select(["tools/ci_storage_prune.py"], "pull_request", manifest)
        assert "ci_tooling" in (selection.get("surfaces") or []), (
            "a diff to the prune tool must select the surface that carries its suite, "
            f"got {selection.get('surfaces')!r}"
        )
        files = selection.get("test_files")
        assert files != "ALL" or selection.get("full") is True, (
            "test_files == 'ALL' without full=True would make this pin vacuous"
        )
        if files != "ALL":
            assert "test_ci_storage_retention.py" in files, (
                "the prune tool's own safety suite is no longer selected by a diff to it"
            )


# ── 3. the tool: the runs drain ──────────────────────────────────────────────


class Gateway:
    """A scripted GitHub: `(method, path) -> (status, payload)`, with a call log.

    The tool is exercised through its real request seam, so the paths it builds, the
    ordering it chooses and the exit codes it returns are all under test — not a
    re-implementation of them.
    """

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple[str, str]] = []
        self.gone: set[int] = set()

    def __call__(self, method, path, *, token=None, timeout=60.0, retries=2, deadline=None):
        self.calls.append((method, path))
        # Paginated reads: these fixtures describe ONE page, so a deeper page is empty.
        # Without this the fake would hand the same rows back forever, which is not a
        # property of the real API (it is what "the sweep converged" looks like).
        import re as _re

        page = _re.search(r"[?&]page=(\d+)", path)
        if page and int(page.group(1)) > 1:
            return 200, {"workflow_runs": [], "actions_caches": []}
        import re as _re

        if method == "DELETE":
            # Deleting a run is REAL state: the next listing must not hand it back, or
            # the sweep would appear non-converging for a reason the API does not have.
            hit = _re.search(r"/actions/runs/(\d+)$", path)
            if hit:
                self.gone.add(int(hit.group(1)))
        for (want_method, fragment), answer in self.routes.items():
            if want_method == method and fragment in path:
                status, payload = answer
                if isinstance(payload, dict) and "workflow_runs" in payload:
                    payload = dict(payload)
                    payload["workflow_runs"] = [
                        r for r in payload["workflow_runs"] if r.get("id") not in self.gone
                    ]
                return status, payload
        if method == "DELETE":
            return 204, {}
        # The open-PR exemption reads this FIRST on every drain; no PR in flight is the
        # normal state of these fixtures, so the default is an empty list (not `{}`, which
        # the tool rightly refuses as unparseable).
        if "/pulls" in path:
            return 200, []
        return 200, {}

    def deletes(self, fragment: str = "") -> list[str]:
        return [p for m, p in self.calls if m == "DELETE" and fragment in p]


@pytest.fixture
def gateway(monkeypatch):
    def install(routes):
        gw = Gateway(routes)
        monkeypatch.setattr(P, "_request", gw)
        monkeypatch.setattr(P, "_token", lambda: "test-token")
        return gw

    return install


def _run(run_id: int, status: str, created_at: str, head_sha: str = "sha-not-a-pr") -> dict:
    # `head_sha` is DEFAULTED, not optional: a real run always carries one, and the drain
    # now SKIPS a row without it rather than defaulting to "" (which would silently bypass
    # the open-PR exemption — the one fail-open on the destructive path).
    return {
        "id": run_id,
        "status": status,
        "created_at": created_at,
        "name": "Python CI",
        "head_branch": "main",
        "head_sha": head_sha,
    }


class TestRunsDrain:
    def test_a_truncated_open_PR_listing_refuses_rather_than_deleting_a_live_PR_s_run(
        self, monkeypatch
    ):
        """The open-PR set is the ONE enumeration whose truncation makes the drain delete an
        OPEN PR's runs — taking their check-runs with them, which the module docstring calls
        a bigger defect than the bill it saves. At its 10-page cap with a FULL last page the
        set is short, so the read is refused instead of returning a set it cannot vouch
        for. (Same refusal this file already makes for `workflow_runs`/`actions_caches`, and
        the same class as the `truncated` flag on the 30-page run cap.)

        Exposure today is nil — this repo has ~21 open PRs — so this pins the bound, not an
        incident."""
        pages = {"n": 0}

        def always_a_full_page(method, path, *, token=None, timeout=60.0, retries=2, deadline=None):
            if "/pulls" in path:
                pages["n"] += 1
                # A faithful shape: the repo has MORE than 10 pages of open PRs, so the
                # cap is reached with a full last page. Beyond the cap the real API answers
                # empty — which is exactly what makes a silent `break` look like
                # convergence instead of truncation.
                if pages["n"] > P._OPEN_PR_PAGE_CAP:
                    return 200, []
                return 200, [{"head": {"sha": f"sha{pages['n']}-{i}"}} for i in range(100)]
            return 200, {"workflow_runs": []}

        monkeypatch.setattr(P, "_request", always_a_full_page)
        monkeypatch.setattr(P, "_token", lambda: "t")
        with pytest.raises(P.Unmeasured) as exc:
            P.prune_runs("o/r", token="t", keep_days=7, apply=True)
        assert "truncated" in str(exc.value)
        assert pages["n"] == P._OPEN_PR_PAGE_CAP

    def test_a_live_run_is_never_deleted(self, gateway):
        gw = gateway(
            {
                ("GET", "/actions/runs"): (
                    200,
                    {
                        "workflow_runs": [
                            _run(1, "in_progress", "2026-11-01T00:00:00Z"),
                            _run(2, "queued", "2026-11-01T00:00:00Z"),
                            _run(3, "completed", "2026-11-01T00:00:00Z"),
                        ]
                    },
                )
            }
        )
        report = P.prune_runs("o/r", token="t", keep_days=7, apply=True)
        # 2 per listing pass, and the pass is re-read once after a deletion (the page
        # window shifts) — the count is not the invariant, the ABSENCE of a delete is.
        assert report["skipped_incomplete"] >= 2
        assert gw.deletes() == ["/repos/o/r/actions/runs/3"], (
            "deleting a queued/in-progress run CANCELS it — this is the one destructive "
            "line that must never fire on unfinished work"
        )

    def test_a_200_without_the_runs_key_is_unmeasured_not_converged(self, gateway):
        """A 200 whose LISTING key is missing is schema drift, not "nothing left to
        drain". Folded to `[]` it reported `examined=0 / truncated=False` and exited 0,
        so the workflow's summary printed `storage retention: complete` and went green
        over a backlog that was never enumerated — the fail-open this tool exists to
        remove, on its own destructive path. Same refusal `_cache_usage` makes for a
        missing `active_caches_size_in_bytes`."""
        gateway({("GET", "/actions/runs"): (200, {"total_count": 2500})})
        with pytest.raises(P.Unmeasured):
            P.prune_runs("o/r", token="t", keep_days=7, apply=True)

    def test_the_wall_clock_bound_returns_a_report_instead_of_being_killed(
        self, gateway, monkeypatch
    ):
        """The attempt cap bounds the COUNT, not the CLOCK. A counted attempt is 1 request
        plus 1 s pace only for the non-retried refusal class; for a rate-limit 403 it is 3
        requests and its backoff, so 400 attempts can exceed the job's `timeout-minutes: 30`
        — and a pass KILLED at the timeout writes no report, losing every counter. A pass
        that hits the clock must RETURN its report with the truncation flag set."""
        # ⛔ Driven through the REAL `_request` (patched at the `urlopen` syscall
        # boundary), not a fake of it. Every other test in this file monkeypatches
        # `P._request`, so reverting `_request`'s own `raise DeadlineReached` back to the
        # pre-fix `return 0, {...}` left the whole suite green while the shipped behaviour
        # went back to exit 3 / a fabricated refusal. This is the case that sees it.
        clock = {"t": 1000.0}
        monkeypatch.setattr(P, "_now", lambda: clock["t"])

        def advance(seconds):
            clock["t"] += seconds

        monkeypatch.setattr(P, "_SLEEP", advance)

        class _Resp:
            def __init__(self, status, payload):
                self.status = status
                self._body = json.dumps(payload).encode()

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            url = req.full_url
            if "/pulls" in url:
                return _Resp(200, [])
            if req.get_method() == "DELETE":
                advance(34.0)  # one throttled mutation costs real wall clock
                return _Resp(204, {})
            return _Resp(
                200,
                {
                    "workflow_runs": [
                        _run(i, "completed", "2026-11-01T00:00:00Z") for i in range(1, 101)
                    ]
                },
            )

        monkeypatch.setattr(P.urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setenv("GH_TOKEN", "t")
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            rc = P.main(
                ["--repo", "o/r", "--scope", "runs", "--apply", "--json", "--max-seconds", "71"]
            )
        assert rc == 0, "the pass that HONOURED its bound must not red (exit 1) or warn (3)"
        body = json.loads(buffer.getvalue())
        assert body["runs"]["deadline_hit"] is True
        assert body["runs"]["failure_count"] == 0, (
            "a DELETE that was never attempted was reported as refused by the API"
        )
        assert not body.get("unmeasured"), (
            "a read the bound prevented was reported as unmeasured — that sends an operator "
            "to re-mint a credential for a request that was never made"
        )
        assert body["runs"]["deleted"] < 100, "the bound did not stop the drain"

    def test_the_clock_bounds_a_page_not_just_the_pages(self, gateway, monkeypatch):
        """⛔ The check must be INSIDE the row loop. Consulted only between pages, one page
        of 100 paced/throttled DELETEs outran a 1200 s bound by 10x (measured) — and a pass
        killed at the job timeout writes NO report. A fake clock advances 100 s per
        mutation, so a per-page-only check would let all 100 through."""
        clock = {"t": 1000.0}
        gw = gateway(
            {
                ("GET", "/actions/runs"): (
                    200,
                    {
                        "workflow_runs": [
                            _run(i, "completed", "2026-11-01T00:00:00Z") for i in range(1, 101)
                        ]
                    },
                )
            }
        )
        monkeypatch.setattr(P, "_now", lambda: clock["t"])

        def slow_delete(method, path, *, token=None, timeout=60.0, retries=2, deadline=None):
            if method == "DELETE":
                clock["t"] += 100.0  # one throttled, retried DELETE
            return gw(
                method, path, token=token, timeout=timeout, retries=retries, deadline=deadline
            )

        monkeypatch.setattr(P, "_request", slow_delete)
        report = P.prune_runs(
            "o/r", token="t", keep_days=7, apply=True, max_deletes=400, max_seconds=250
        )
        assert report["truncated"] is True
        assert len(gw.deletes()) <= 3, (
            f"{len(gw.deletes())} deletions for a 250 s bound at 100 s each — the clock is "
            "being consulted between pages instead of between rows"
        )

    def test_request_refuses_an_attempt_that_would_begin_past_the_deadline(self, monkeypatch):
        """⛔ The guard itself, pinned DIRECTLY. `DeadlineReached` must be raised by
        `_request`, not merely handled at the call sites: reverted to the pre-fix
        `return 0, {...}` a mutation beginning past the bound is classified "not in
        (200, 204, 404)", recorded as a fabricated API refusal, and the tick exits 1 —
        and on a READ it surfaces as `Unmeasured (HTTP 0)`, telling an operator to
        re-mint a credential. A call-site-only pin cannot see either: it never reaches
        this branch."""
        clock = {"t": 1000.0}
        monkeypatch.setattr(P, "_now", lambda: clock["t"])
        monkeypatch.setattr(
            P.urllib.request,
            "urlopen",
            lambda *a, **k: pytest.fail("an attempt was made past the deadline"),
        )
        with pytest.raises(P.DeadlineReached):
            P._request("GET", "/x", token="t", deadline=clock["t"] - 1)

    def test_the_report_render_survives_a_partial_scope_report(self, capsys):
        """⛔ The RENDER must never crash on a shape it did not build. A scope that returns
        a partial report (an enumeration bound, or the `main()` backstop) raised KeyError
        here — and `mirror-images.yml` runs the packages scope WITHOUT `--json`, so the
        crash reddED a job that had honoured its own bound and lost the very report the
        bound exists to preserve."""
        partial = {"scope": "x", "deadline_hit": True, "truncated": True, "dry_run": False}
        P._emit({"runs": dict(partial), "caches": dict(partial), "packages": dict(partial)})
        out = capsys.readouterr().out
        assert "TRUNCATED" in out and "DEADLINE" in out

    def test_a_FLOOR_BLOCKED_cache_sweep_SAYS_SO(self, gateway, capsys):
        """⛔ Over target with nothing it may evict must not read as a clean pass. The report
        carried `floor_blocked` and NOBODY read it — not the render, not `main`, not the
        workflow, not a test — so a sweep its own `--cache-keep-min` blocked printed
        `evicted=0` exactly like one with nothing to do, while the comment beside the flag
        promised to "say so rather than reporting a clean pass". This is that promise.
        """
        gateway(
            {
                ("GET", "/actions/cache/usage"): (
                    200,
                    {"active_caches_size_in_bytes": 11 * 1024**3, "active_caches_count": 3},
                ),
                # Three caches, all fresh: nothing is a candidate, and the count is below
                # the default keep-min, so `max_evict` is 0 with the repo over target.
                ("GET", "/actions/caches"): (200, {"actions_caches": []}),
            }
        )
        report = P.prune_caches("o/r", token="t", target_bytes=1, apply=True)
        assert report["floor_blocked"] is True, "the precondition of this test"
        P._emit({"caches": report})
        out = capsys.readouterr().out
        assert "FLOOR BLOCKED" in out, (
            "an operator reading the summary must not see an unchanged byte count with no "
            "reason — the floor is why nothing was evicted"
        )
        # ⛔ The ADVICE must not make the block permanent. `floor_blocked` is
        # `max(0, total - keep_min) == 0`, so RAISING `--cache-keep-min` raises the floor and
        # keeps the sweep blocked forever; the only lever that unblocks it is lowering it.
        # The first version of this line said the opposite, and named freshness as a cause
        # that cannot produce the flag.
        assert "LOWER --cache-keep-min" in out and "raise --cache-keep-min?" not in out, (
            "the remediation must name the lever that unblocks the sweep — raising the floor "
            "is what created the block"
        )

    def test_a_package_whose_deletes_were_REFUSED_does_not_render_status_ok(self, gateway, capsys):
        """`_emit` read `entry.get("status", "ok")` while NOTHING wrote `status`, so its
        default was unconditional: a package whose every DELETE the API refused summarised
        as `status=ok`, in the two shipped callers that quote this line into the step summary
        without `--json`. The render reads a field the loop now produces.
        """
        page = [
            {
                "id": 1,
                "created_at": "2026-12-10T00:00:00Z",
                "metadata": {"container": {"tags": ["latest"]}},
            },
            {
                "id": 2,
                "created_at": "2026-12-09T00:00:00Z",
                "metadata": {"container": {"tags": []}},
            },
        ]
        gateway(
            {
                ("GET", "/packages/container/img/versions"): (200, page),
                ("DELETE", "/versions/2"): (403, {"message": "forbidden"}),
            }
        )
        report = P.prune_packages("o/r", token="t", packages=["img"], keep=1, apply=True)
        assert report["packages"][0]["failure_count"] == 1, "the precondition of this test"
        P._emit({"packages": report})
        out = capsys.readouterr().out
        assert "status=failed(1)" in out and "status=ok" not in out, (
            "a refused delete must not read as ok in the line an operator sees"
        )

    def test_the_cache_arm_starts_its_clock_before_its_first_read(self, monkeypatch):
        """`max_seconds` is the parameter a caller reaches for when it wants a bound but has
        no deadline to hand over — and the clock used to start AFTER the two usage reads, so
        that path issued both of them wholly unbounded (no per-attempt clamp, no backoff
        clamp) while believing it was bounded. `prune_runs` starts its clock before its first
        read. `prune_runs` starts its clock before its first read; this pins the same order for
        caches, so every request the arm makes carries a deadline instead of the first two
        going out unbounded.
        """
        asked: list[str] = []
        deadlines: list[float | None] = []

        def spy(method, path, *, token=None, timeout=60.0, retries=2, deadline=None):
            asked.append(path)
            deadlines.append(deadline)
            return 200, {"active_caches_size_in_bytes": 1, "active_caches_count": 1}

        monkeypatch.setattr(P, "_request", spy)
        P.prune_caches("o/r", token="t", max_seconds=60.0)
        assert asked, "the cache arm must still read"
        assert all(d is not None for d in deadlines), (
            f"{sum(d is None for d in deadlines)} request(s) were issued with no deadline "
            "while `max_seconds` was in force — the clock started after the reads, so the "
            "one parameter that exists to bound them bounded nothing"
        )

    def test_the_default_is_a_plan(self, gateway):
        gw = gateway(
            {
                ("GET", "/actions/runs"): (
                    200,
                    {"workflow_runs": [_run(9, "completed", "2026-11-01T00:00:00Z")]},
                )
            }
        )
        report = P.prune_runs("o/r", token="t", keep_days=7)
        assert report["deleted"] == 1 and report["dry_run"] is True
        assert gw.deletes() == [], "an unarmed run must not delete anything"

    def test_a_run_newer_than_the_cutoff_survives_even_if_listed(self, gateway):
        from datetime import datetime

        fresh = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        gw = gateway(
            {("GET", "/actions/runs"): (200, {"workflow_runs": [_run(4, "completed", fresh)]})}
        )
        report = P.prune_runs("o/r", token="t", keep_days=7, apply=True)
        assert report["deleted"] == 0
        assert gw.deletes() == []

    def test_every_bulk_delete_is_paced(self, gateway, monkeypatch):
        """GitHub: "if you are making a large number of POST/PATCH/PUT/DELETE requests,
        wait at least one second between each request". The drain issues up to
        `--max-deletes` of them; an unpaced loop trips the SECONDARY rate limit, whose
        answer is a 403, and then the pass aborts mid-way."""
        paced: list[float] = []
        monkeypatch.setattr(P, "_SLEEP", lambda seconds: paced.append(seconds))
        gateway(
            {
                ("GET", "/actions/runs"): (
                    200,
                    {
                        "workflow_runs": [
                            _run(1, "completed", "2026-01-01T00:00:00Z"),
                            _run(2, "completed", "2026-01-01T00:00:00Z"),
                        ]
                    },
                ),
                ("DELETE", "/actions/runs/"): (204, {}),
            }
        )
        report = P.prune_runs("o/r", token="t", keep_days=7, apply=True, max_deletes=2)
        assert report["deleted"] == 2
        assert len(paced) == 2, (
            "each mutation must wait the documented gap — got "
            f"{len(paced)} pacing call(s) for {report['deleted']} deletion(s)"
        )

    def test_the_cache_and_package_sweeps_are_paced_too(self, gateway, monkeypatch):
        """Cycle 3's finding 1 was a repair applied in ONE of three mutation loops, with no
        test able to see the other two. The runs drain is pinned above; this pins the
        remaining two, and it is not vacuous: with these two ``_pace()`` calls removed the
        whole suite stayed green (measured, 2026-12-11)."""
        paced: list[float] = []
        monkeypatch.setattr(P, "_SLEEP", lambda seconds: paced.append(seconds))
        gw = gateway(
            {
                ("GET", "/actions/cache/usage"): (
                    200,
                    {"active_caches_size_in_bytes": 11 * 1024**3, "active_caches_count": 5},
                ),
                ("GET", "/actions/caches"): (
                    200,
                    {
                        "actions_caches": [
                            _cache(1, "old-a", 6 * 1024**3, OLD),
                            _cache(2, "old-b", 6 * 1024**3, OLD),
                        ]
                    },
                ),
                ("DELETE", "/actions/caches"): (204, {}),
                ("GET", "/packages/container/img/versions"): (
                    200,
                    [
                        {
                            "id": vid,
                            "created_at": f"2026-01-0{vid}T00:00:00Z",
                            "metadata": {"container": {"tags": []}},
                        }
                        for vid in (1, 2, 3, 4)
                    ],
                ),
            }
        )
        cache_report = P.prune_caches("o/r", token="t", apply=True, keep_min=1, target_bytes=1)
        package_report = P.prune_packages("o/r", token="t", packages=["img"], keep=1, apply=True)
        deletions = cache_report["evicted"] + package_report["deleted"]
        assert deletions == 2 + 3, (cache_report["evicted"], package_report["deleted"])
        assert len(paced) == deletions, (
            "every mutation in every sweep waits the documented gap — got "
            f"{len(paced)} pacing call(s) for {deletions} deletion(s)"
        )
        assert gw.deletes("/actions/caches/")
        assert gw.deletes("/versions/")

    def test_a_refusal_storm_is_bounded_by_the_cap_not_by_successes(self, monkeypatch):
        """The cap must count ATTEMPTS. Counting successes let a refusal storm run
        unbounded: every DELETE fails, `page_deletes` stays 0, the window advances, and the
        pass walks all 30 pages. Measured before the fix: 3,000 DELETE attempts against a
        `--max-deletes 400` (7.5x the cap) and a documented 1,000 requests/hour budget — at
        the shipped 1 s pacing ~50 min, past `timeout-minutes: 30`, so the tick was killed
        BEFORE the report was written and the verdict step never ran."""
        pages = {"n": 0}

        def every_delete_refused(
            method, path, *, token=None, timeout=60.0, retries=2, deadline=None
        ):
            if method == "DELETE":
                return 500, {"message": "server error"}
            if "/actions/runs" in path:
                pages["n"] += 1
                # Enough pages that a successes-only cap would walk every one of them.
                return 200, {
                    "workflow_runs": [
                        _run(pages["n"] * 100 + i, "completed", "2026-11-01T00:00:00Z")
                        for i in range(100)
                    ]
                }
            return 200, []

        monkeypatch.setattr(P, "_request", every_delete_refused)
        monkeypatch.setattr(P, "_token", lambda: "t")
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        report = P.prune_runs("o/r", token="t", keep_days=7, apply=True, max_deletes=400)
        assert report["deleted"] == 0
        attempts = report["failure_count"]
        assert attempts <= 400, (
            f"{attempts} DELETE attempts against a 400 cap — a refusal storm is unbounded "
            "by successes, and the budget it burns is the repo token's"
        )
        assert report["truncated"] is True

    def test_an_open_pull_requests_runs_are_never_drained(self, gateway):
        """Deleting a run takes its CHECK-RUNS with it, so draining a live PR's history
        mutates the PR's check state — and a check-run the merge rail cannot resolve is
        UNKNOWN, which BLOCKS. Measured 2026-12-11: four open PRs were past the cutoff."""
        gw = gateway(
            {
                ("GET", "/pulls"): (200, [{"number": 1, "head": {"sha": "live"}}]),
                ("GET", "/actions/runs"): (
                    200,
                    {
                        "workflow_runs": [
                            _run(1, "completed", "2026-01-01T00:00:00Z"),
                            dict(_run(2, "completed", "2026-01-01T00:00:00Z"), head_sha="live"),
                        ]
                    },
                ),
            }
        )
        report = P.prune_runs("o/r", token="t", keep_days=7, apply=True)
        # A page is re-read after a deletion (the window shifts), so a skipped row can be
        # counted twice — the invariant is the ABSENCE of a delete, never this count.
        assert report["skipped_open_pr"] >= 1
        assert gw.deletes("/actions/runs/") == ["/repos/o/r/actions/runs/1"]

    def test_a_refusal_after_deletions_still_reports_them(self, gateway):
        """Measured defect: the pass deleted 3 runs, then the listing 403'd, and the report
        came back with NO `runs` key — so the summary said "nothing happened" while the
        artifacts were already gone."""
        state = {"page": 0}

        def scripted(method, path, *, token=None, timeout=60.0, retries=2, deadline=None):
            if method == "DELETE":
                return 204, {}
            if "/pulls" in path:  # the open-PR exemption reads this first
                return 200, [{"head": {"sha": "live"}}]
            state["page"] += 1
            if state["page"] == 1:
                return 200, {
                    "workflow_runs": [
                        _run(1, "completed", "2026-01-01T00:00:00Z", head_sha="live"),
                        _run(2, "completed", "2026-01-01T00:00:00Z"),
                    ]
                }
            return 403, {"message": "You have exceeded a secondary rate limit"}

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(P, "_request", scripted)
        monkeypatch.setenv("GH_TOKEN", "t")
        try:
            import contextlib
            import io
            import json as _json

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                rc = P.main(["--repo", "o/r", "--scope", "runs", "--apply", "--json"])
        finally:
            monkeypatch.undo()
        assert rc == 3, "a mid-pass refusal is UNMEASURED, not a clean pass"
        report = _json.loads(buffer.getvalue())
        assert report["runs"]["deleted"] == 1 and report["runs"].get("unmeasured"), (
            "the deletion that DID happen must survive into the report"
        )
        # ⛔ The refusal path must carry EVERY counter it accumulated, not just `deleted`:
        # `skipped_open_pr` was dropped here once and nothing noticed, which is how it was
        # found. Nothing reads the field today, so an absent/dropped value is silent.
        assert report["runs"]["skipped_open_pr"] >= 1, (
            "a pass that had already exempted a live-PR run reported 0 for it — the "
            "refusal path dropped a counter it had accumulated"
        )

    def test_an_unreadable_listing_is_unmeasured_not_clean(self, gateway):
        gateway({("GET", "/actions/runs"): (403, {"message": "Resource not accessible"})})
        with pytest.raises(P.Unmeasured):
            P.prune_runs("o/r", token="t")


# ── 4. the tool: the cache bound ─────────────────────────────────────────────


def _cache(cid: int, key: str, size: int, accessed: str) -> dict:
    return {
        "id": cid,
        "key": key,
        "size_in_bytes": size,
        "last_accessed_at": accessed,
        "created_at": accessed,
    }


OLD = "2026-01-01T00:00:00Z"


class TestCacheBound:
    def _routes(self, entries, usage, count):
        return {
            ("GET", "/actions/cache/usage"): (
                200,
                {"active_caches_size_in_bytes": usage, "active_caches_count": count},
            ),
            ("GET", "/actions/caches"): (200, {"actions_caches": entries}),
            ("DELETE", "/actions/caches"): (204, {}),
        }

    def test_under_target_deletes_nothing(self, gateway):
        gw = gateway(self._routes([_cache(1, "big", 10**9, OLD)], 5 * 1024**3, 3))
        report = P.prune_caches("o/r", token="t", apply=True)
        assert report["under_target"] is True and report["evicted"] == 0
        assert gw.deletes() == []

    def test_the_under_target_report_still_carries_projected_bytes(self, gateway):
        """Under target is the STEADY STATE the drain exists to reach, and the workflow's
        verdict step renders `after=<projected_bytes>`. Left unset on that early return it
        printed `cache usage=… after=None evicted=0` every 30 minutes — the operator's
        readout reading `None`, which is indistinguishable from \"the field did not
        report\". Evicting nothing means projected equals current usage."""
        gateway(self._routes([_cache(1, "big", 10**9, OLD)], 5 * 1024**3, 3))
        report = P.prune_caches("o/r", token="t", apply=True)
        assert report["projected_bytes"] == 5 * 1024**3

    def test_the_byte_bound_is_met_by_evicting_the_LARGEST_stale_cache(self, gateway):
        """Measured on this repo: an LRU-first sweep freed 8.8 MB across 100 deletions
        (the tail is ~88 KB `pytest-lastfailed-*` churn) while the overage was 1.03 GB.
        Ordering is a COST decision; this pins the one that actually converges."""
        entries = [
            _cache(1, "tiny", 88_000, OLD),
            _cache(2, "uv-big", 3 * 1024**3, OLD),
            _cache(3, "pip-mid", 1 * 1024**3, OLD),
        ]
        gw = gateway(self._routes(entries, 11 * 1024**3, 3))
        report = P.prune_caches("o/r", token="t", apply=True, keep_min=1, target_bytes=9 * 1024**3)
        assert report["evicted"] == 1
        assert gw.deletes("/actions/caches/") == ["/repos/o/r/actions/caches/2"], (
            "the largest stale cache is the one that meets the bound in one deletion"
        )
        assert report["projected_bytes"] <= 9 * 1024**3

    def test_a_freshly_used_cache_is_never_evicted(self, gateway):
        """A live job just restored it; pulling it out to hit a byte target is the
        collateral damage this guard exists to prevent.

        ⛔ ``keep_min=1`` is LOAD-BEARING. With the shipped default (40) and only 5 active
        caches, ``max_evict = max(0, 5 - 40) = 0``, so the sweep breaks on the KEEP-MIN
        FLOOR before it ever inspects a candidate: deleting the freshness guard outright
        left this test green (measured by a mutant, review cycle 3, finding 3). At
        ``keep_min=1`` the floor no longer binds, so the only thing that can keep the
        fresh cache is the guard this test names.
        """
        from datetime import datetime

        fresh = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        gw = gateway(self._routes([_cache(7, "in-use", 5 * 1024**3, fresh)], 11 * 1024**3, 5))
        report = P.prune_caches(
            "o/r", token="t", apply=True, keep_min=1, keep_minutes=60, target_bytes=9 * 1024**3
        )
        assert report["evicted"] == 0
        assert gw.deletes() == []
        assert any("recently-used" in s.get("reason", "") for s in report["skipped"]), (
            "the fresh cache must be skipped BY THE FRESHNESS GUARD — otherwise the "
            "keep-min floor is what the assertion is measuring"
        )

    def test_a_200_without_the_usage_field_is_unmeasured_not_zero(self, gateway):
        """Folding a missing field to 0 bytes reports `under_target` and exits 0 on an
        unbounded cache — the same fail-open the count guard refuses."""
        gateway({("GET", "/actions/cache/usage"): (200, {"active_caches_count": 3})})
        with pytest.raises(P.Unmeasured):
            P.prune_caches("o/r", token="t", apply=True)

    @pytest.mark.parametrize("null_value", [None, "", "12345"])
    def test_a_NULL_usage_field_is_unmeasured_not_zero(self, gateway, null_value):
        """The KEY being present is not a MEASUREMENT. `int(x or 0)` folds a JSON `null`
        (or a proxy's "") to 0, which reports `under_target` and exits 0 on a 10 GB cache —
        the same fail-open as a missing key, reached one step later."""
        gateway(
            {
                ("GET", "/actions/cache/usage"): (
                    200,
                    {"active_caches_size_in_bytes": null_value, "active_caches_count": 247},
                )
            }
        )
        with pytest.raises(P.Unmeasured):
            P.prune_caches("o/r", token="t", apply=True)

    def test_a_200_without_the_caches_key_is_unmeasured_not_zero(self, gateway):
        """Folded to `[]`, a 200 without `actions_caches` reports an under-target cache
        and exits 0 on an unreadable one."""
        gateway(
            {
                ("GET", "/actions/cache/usage"): (
                    200,
                    {"active_caches_size_in_bytes": 11 * 1024**3, "active_caches_count": 5},
                ),
                ("GET", "/actions/caches"): (200, {"total_count": 5}),
            }
        )
        with pytest.raises(P.Unmeasured):
            P.prune_caches("o/r", token="t", apply=True)

    def test_a_cache_refusal_storm_is_bounded_by_the_cap_not_by_successes(self, gateway):
        """Same shape as the runs cap: `projected` never decreases and `evicted` never
        rises when the DELETE is refused, so a successes-only bound walks every candidate.
        60 caches with `--cache-keep-min 40` allows 20 evictions; the refusals must not
        become 60 attempts against the repo token's 1,000 requests/hour."""
        entries = [_cache(i, f"c{i}", 10**9, OLD) for i in range(1, 61)]
        gw = gateway(
            {
                ("GET", "/actions/cache/usage"): (
                    200,
                    {"active_caches_size_in_bytes": 11 * 1024**3, "active_caches_count": 60},
                ),
                ("GET", "/actions/caches"): (200, {"total_count": 60, "actions_caches": entries}),
                ("DELETE", "/actions/caches"): (500, {"message": "server error"}),
            }
        )
        report = P.prune_caches("o/r", token="t", apply=True, target_bytes=1, keep_min=40)
        assert report["evicted"] == 0
        assert report["failure_count"] <= 20, (
            f"{report['failure_count']} DELETE attempts against a 20-eviction cap"
        )
        assert len(gw.deletes()) <= 20

    def test_the_keep_min_floor_caps_the_sweep(self, gateway):
        entries = [_cache(i, f"c{i}", 10**9, OLD) for i in range(1, 6)]
        gateway(self._routes(entries, 11 * 1024**3, 5))
        report = P.prune_caches("o/r", token="t", apply=True, keep_min=4, target_bytes=1)
        assert report["evicted"] == 1, "the floor allows total-keep_min deletions, not more"


# ── 5. the tool: GHCR retention ──────────────────────────────────────────────


class TestPackageRetention:
    def _version(self, vid, created, *tags):
        return {"id": vid, "created_at": created, "metadata": {"container": {"tags": list(tags)}}}

    def test_newest_and_protected_tags_survive_and_the_untagged_tail_goes(self, gateway):
        versions = [
            self._version(1, "2026-12-10T00:00:00Z", "latest"),
            self._version(2, "2026-12-09T00:00:00Z", "v4.20.6"),
            self._version(3, "2026-12-08T00:00:00Z"),  # untagged digest
            self._version(4, "2026-12-07T00:00:00Z"),
            self._version(5, "2026-12-06T00:00:00Z"),
            self._version(6, "2026-12-05T00:00:00Z"),
        ]
        gw = gateway({("GET", "/packages/container/img/versions"): (200, versions)})
        report = P.prune_packages("o/r", token="t", packages=["img"], keep=2, apply=True)
        deleted = {p.rsplit("/", 1)[-1] for p in gw.deletes("/versions/")}
        assert deleted == {"3", "4", "5", "6"}, (
            "keep = the newest N PLUS every protected tag (latest/semver/release-*); "
            "the untagged tail is the accumulation this prunes"
        )
        assert report["deleted"] == 4
        kept = {k["id"] for k in report["packages"][0]["kept"]}
        assert kept == {1, 2}, "the tagged versions must survive whatever the tail looks like"

    def test_a_404_is_UNMEASURED_not_absent(self, gateway):
        """GitHub answers 404 — not 403 — for a package the credential cannot SEE, so
        folding it to `absent` reports a clean GHCR pass while pruning nothing. A
        readable package with no versions answers `200 []`."""
        gateway({("GET", "/packages/container/img/versions"): (404, {"message": "Not Found"})})
        with pytest.raises(P.Unmeasured):
            P.prune_packages("o/r", token="t", packages=["img"], apply=True)

    def test_an_unreadable_package_does_not_erase_an_earlier_packages_refusals(
        self, gateway, monkeypatch
    ):
        """⛔ `failures` is accumulated in a LOCAL list and only folded into `report` after
        the whole package loop, so the report carried by `Unmeasured` said
        `failure_count: 0` beside a per-package entry saying `failed(n)`. `main` derives the
        exit code from that counter, so a LATER unreadable package downgraded exit 1 (a
        refused delete — red) to exit 3 (unmeasured — a warning), turning a real mutation
        failure into a green-on-a-warning in `mirror-images.yml`, which prunes
        `falkordb-server` and then `actionlint`.
        """
        gateway(
            {
                ("GET", "/packages/container/img_ok/versions"): (
                    200,
                    [
                        {
                            "id": 1,
                            "created_at": "2026-12-10T00:00:00Z",
                            "metadata": {"container": {"tags": ["latest"]}},
                        },
                        {
                            "id": 2,
                            "created_at": "2026-12-09T00:00:00Z",
                            "metadata": {"container": {"tags": []}},
                        },
                        {
                            "id": 3,
                            "created_at": "2026-12-08T00:00:00Z",
                            "metadata": {"container": {"tags": []}},
                        },
                    ],
                ),
                ("DELETE", "/versions/2"): (409, {"message": "conflict"}),
                ("DELETE", "/versions/3"): (409, {"message": "conflict"}),
                ("GET", "/packages/container/img_bad/versions"): (404, {"message": "Not Found"}),
            }
        )
        monkeypatch.setenv("GH_TOKEN", "t")
        rc = P.main(
            [
                "--repo",
                "o/r",
                "--scope",
                "packages",
                "--package",
                "img_ok",
                "--package",
                "img_bad",
                "--apply",
                "--json",
                # `--package-keep` defaults to 5, which would keep all three versions and
                # delete nothing; force the floor down so ids 2 and 3 are attempted.
                "--package-keep",
                "1",
            ]
        )
        assert rc == 1, (
            "two refused deletes happened before the unreadable package; exit 3 (unmeasured) "
            "downgrades them to a warning"
        )

    def test_versions_are_PAGINATED_so_the_count_is_the_population(self, monkeypatch):
        """A single `per_page=100` page reports ITS OWN LENGTH as the package's population.
        A package past 100 versions would then be pruned from page 1 only while the report
        published `versions=100`, with nothing in the report, summary or exit code saying
        the tail was never read — the accumulation this scope exists to drain, and the
        daily-moving `latest` tag in `mirror-images.yml` is exactly the shape that reaches
        it. Hitting the enumeration bound is REPORTED (`truncated`), not silently applied.
        """
        page_one = [self._version(i, "2026-12-10T00:00:00Z") for i in range(1, 101)]
        tail = [self._version(1000 + i, "2025-01-01T00:00:00Z") for i in range(5)]
        seen = {"versions": 0, "pages": 0}

        def paged(method, path, *, token=None, timeout=60.0, retries=2, deadline=None):
            if "/versions" not in path:
                return 200, {"owner": {"type": "User"}}
            seen["pages"] += 1
            return (200, page_one) if seen["pages"] == 1 else (200, tail)

        monkeypatch.setattr(P, "_request", paged)
        report = P.prune_packages("o/r", token="t", packages=["img"], keep=1, apply=False)
        entry = report["packages"][0]
        assert entry["versions"] == 105, (
            "every version across pages must be enumerated — the count the report publishes "
            "is the population, not one page's length"
        )
        assert seen["pages"] == 2, "a SHORT page ends the walk; there is no third request"
        assert entry["truncated"] is False and report["truncated"] is False

    def test_hitting_the_page_bound_is_REPORTED_and_does_not_taint_the_next_package(
        self, monkeypatch
    ):
        """The 50-page bound has to be VISIBLE (`truncated`), because the alternative is a
        report that reads as the whole population when the tail was never read. And it is
        a PER-PACKAGE fact: a shared flag would mark every later package TRUNCATED and
        send an operator to re-run for a package that was read whole. Both live in exactly
        the path that had no coverage.
        """
        full_page = [self._version(i, "2026-12-10T00:00:00Z") for i in range(1, 101)]
        pages_read = {"pkg": ""}

        def paged(method, path, *, token=None, timeout=60.0, retries=2, deadline=None):
            if "/versions" not in path:
                return 200, {"owner": {"type": "User"}}
            # `big` always answers a FULL page, so its walk runs to the bound; `small`
            # answers one short page and must come back un-truncated despite that.
            if "big" in path:
                return 200, full_page
            pages_read["pkg"] = "small"
            return 200, [self._version(9, "2026-01-01T00:00:00Z")]

        monkeypatch.setattr(P, "_request", paged)
        report = P.prune_packages("o/r", token="t", packages=["big", "small"], keep=1, apply=False)
        big, small = report["packages"]
        assert big["truncated"] is True, "a full last page at the bound means the tail exists"
        assert report["truncated"] is True, "the scope summary needs to carry it too"
        assert big["versions"] == 5000, "the walk stops AT the bound, not before it"
        assert small["truncated"] is False, (
            "`small` was read whole — a shared report-level flag would wrongly mark it "
            "TRUNCATED and send the operator to re-run for nothing"
        )

    def test_the_deadline_stops_the_packages_arm_MID_PACKAGE_without_fabricated_failures(
        self, monkeypatch
    ):
        """The packages arm is the only scope with no delete cap, so the clock is its only
        bound — and it must bite INSIDE the version loop, not only at the package or page
        boundary. ⛔ A clock that advances per DELETE is the only input that can tell the
        three checks apart: an already-expired `deadline=now-1` fires at whichever check it
        reaches first and passes with ANY ONE of them present, so it pins none of them
        (mutation-verified: with that degenerate input, deleting the per-version check left
        the whole file green).

        `DeadlineReached` exists precisely so the bound is not misread as "the API refused my
        delete" — which reds the tick for honouring its own bound.
        """
        clock = {"t": 1000.0}
        page = [self._version(i, "2026-12-10T00:00:00Z") for i in range(1, 101)]
        deletes = {"n": 0}

        def routed(method, path, *, token=None, timeout=60.0, retries=2, deadline=None):
            if "/versions" not in path:
                return 200, {"owner": {"type": "User"}}
            if method == "DELETE":
                deletes["n"] += 1
                clock["t"] += 100.0  # one paced/throttled DELETE
                return 204, {}
            return 200, page

        monkeypatch.setattr(P, "_now", lambda: clock["t"])
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        monkeypatch.setattr(P, "_request", routed)
        # 250 s at 100 s per DELETE, with an enumeration that costs nothing: the bound must
        # bite after a handful of versions even though 100 are offered.
        report = P.prune_packages(
            "o/r", token="t", packages=["img"], keep=1, apply=True, deadline=1000.0 + 250.0
        )
        assert report["deadline_hit"] is True, "a bound that BIT must be reported"
        assert deletes["n"] <= 3, (
            f"{deletes['n']} deletions for a 250 s bound at 100 s each — the clock is not "
            "consulted per VERSION, and this is the only scope with no delete cap"
        )
        assert report["failure_count"] == 0, (
            "a delete that was never attempted is not an API refusal — counting it reds "
            "the tick for honouring its own bound"
        )
        # ⛔ The package's own line must not read `ok` when the clock cut it short. The loop
        # has TWO clock exits (top-of-iteration and `DeadlineReached`); this test drives the
        # top-of-iteration one, which is the route a throttled DELETE actually takes, and it
        # was the one that left `pkg_deadline` unset — so the summary said `status=ok` for a
        # package whose tail was never examined.
        assert report["packages"][0]["status"] == "deadline", (
            f"status={report['packages'][0]['status']!r} for a package the CLOCK cut short "
        )


# ── 6. the exit-code contract (a caller acts on this, not on prose) ──────────


class TestExitCodes:
    def test_a_refused_scope_exits_3_and_never_0(self, gateway, monkeypatch, capsys):
        """'Could not look' is not 'clean'. This is the fail-open class this repo keeps
        removing, and here it would hide an unbounded bill behind a green run.

        ⛔ 3, NOT 2: argparse owns 2 (a bad flag, a non-integer `--run-keep-days`), and a
        caller that folded the two together would green a drain that never ran — the trap
        `tools/gh_write_preflight.py` records as "exit 2 is argparse's own usage error,
        never a verdict"."""
        gateway({("GET", "/actions/cache/usage"): (403, {"message": "needs read:packages"})})
        monkeypatch.setenv("GH_TOKEN", "t")
        rc = P.main(["--repo", "o/r", "--scope", "caches"])
        assert rc == 3, "an unmeasured scope must not read as success"

    def test_a_usage_error_is_2_and_is_never_confused_with_unmeasured(self, gateway, monkeypatch):
        """The two must be distinguishable by a caller, or a renamed flag greens the
        daily drain: `2` is argparse's, `3` is the measurement's."""
        gateway({})
        monkeypatch.setenv("GH_TOKEN", "t")
        with pytest.raises(SystemExit) as exc:
            P.main(["--repo", "o/r", "--scope", "caches", "--not-a-flag"])
        assert exc.value.code == 2

    def test_a_refused_delete_exits_1(self, gateway, monkeypatch):
        gateway(
            {
                ("GET", "/actions/cache/usage"): (
                    200,
                    {"active_caches_size_in_bytes": 11 * 1024**3, "active_caches_count": 60},
                ),
                ("GET", "/actions/caches"): (
                    200,
                    {"actions_caches": [_cache(1, "big", 5 * 1024**3, OLD)]},
                ),
                ("DELETE", "/actions/caches"): (409, {"message": "conflict"}),
            }
        )
        monkeypatch.setenv("GH_TOKEN", "t")
        rc = P.main(["--repo", "o/r", "--scope", "caches", "--apply"])
        assert rc == 1, "a delete that was attempted and refused is a failure, not a pass"

    def test_a_clean_pass_exits_0(self, gateway, monkeypatch):
        gateway(
            {
                ("GET", "/actions/runs"): (200, {"workflow_runs": []}),
                ("GET", "/actions/cache/usage"): (
                    200,
                    {"active_caches_size_in_bytes": 1024, "active_caches_count": 1},
                ),
            }
        )
        monkeypatch.setenv("GH_TOKEN", "t")
        rc = P.main(["--repo", "o/r", "--scope", "runs", "--scope", "caches", "--json"])
        assert rc == 0

    def test_packages_without_a_name_is_a_usage_error_not_a_guess(self, monkeypatch):
        """A guessed package list would either miss the two images this repo publishes or
        reach into another team's package. There is no default."""
        monkeypatch.setenv("GH_TOKEN", "t")
        with pytest.raises(SystemExit) as exc:
            P.main(["--repo", "o/r", "--scope", "packages"])
        assert exc.value.code == 2

    @pytest.mark.parametrize(
        "flag,value",
        [
            ("--max-deletes", "0"),
            ("--max-deletes", "-5"),
            ("--run-keep-days", "0"),
            ("--run-keep-days", "-1"),
            # The THIRD bound, same defect: `deadline == now` returns every scope on its
            # first check with `deadline_hit` set, examines nothing, and still exits 0 —
            # which the workflow maps to `storage retention: complete`.
            ("--max-seconds", "0"),
            ("--max-seconds", "-1"),
            # The two RETENTION FLOORS beside them, where a non-positive value does not
            # merely disable the sweep — it inverts it: `--package-keep 0` drops the
            # newest-N floor so every untagged version (the newest digest included) becomes
            # a delete candidate, and `--cache-keep-min -1` makes `total - keep_min` exceed
            # the population so the sweep can evict past the working set it protects.
            # Irreversible, behind a one-character typo.
            ("--package-keep", "0"),
            ("--package-keep", "-1"),
            ("--cache-keep-min", "-1"),
            ("--cache-keep-minutes", "-1"),
            # `0` is one value from the negative case and is the natural typo for `1`, so it
            # must be covered too: `--cache-keep-min 0` makes `max_evict == total` (the whole
            # population evictable) and `--cache-keep-minutes 0` marks every cache older than
            # a second stale, including one a live job is restoring.
            ("--cache-keep-min", "0"),
            ("--cache-keep-minutes", "0"),
        ],
    )
    def test_a_degenerate_bound_is_a_usage_error_not_a_silent_no_op(self, flag, value, monkeypatch):
        """Two of these bounds are free-text `workflow_dispatch` inputs (`--max-deletes`,
        `--run-keep-days`), and each failed SILENTLY. `--max-deletes 0` makes
        `while deleted < max_deletes` false on entry: exit 0, `truncated: False`, and the
        summary reports `complete` having drained nothing — an operator reading "plan
        only" as `max_deletes: 0` instead of `apply: false` gets a permanent no-op
        indistinguishable from convergence. A non-positive `--run-keep-days` puts the
        cutoff in the FUTURE, so the drain targets same-day completed runs (main's
        post-merge runs).

        `--max-seconds` is NOT a dispatch input — no workflow passes it
        (`grep -rn max-seconds .github/workflows/` finds prose only), so it is reachable
        only from an operator's shell. It is validated for the same reason: the value the
        shipped jobs run under is the DEFAULT (1200 s), and a human typing `0` there gets
        the same permanent no-op. Exit 2 reds in the shipped workflow, so the typo is
        loud."""
        monkeypatch.setenv("GH_TOKEN", "t")
        with pytest.raises(SystemExit) as exc:
            P.main(["--repo", "o/r", "--scope", "runs", flag, value])
        assert exc.value.code == 2


# ── 7. bounded rate-limit soft-stop + job-log diagnostics (#16425) ───────────


class TestRateLimitSoftStop:
    @pytest.mark.parametrize(
        "status,payload,expected",
        [
            (429, {"message": "Too Many Requests"}, True),
            (403, {"message": "API rate limit exceeded"}, True),
            (403, {"message": "You have exceeded a secondary rate limit"}, True),
            (403, {"message": "abuse detection mechanism"}, True),
            (403, {"message": "Resource not accessible by integration"}, False),
            (403, {"message": "forbidden"}, False),
            (409, {"message": "conflict"}, False),
            (422, {"message": "Validation Failed"}, False),
            (500, {"message": "server error"}, False),
            (0, {"message": "transport: timed out"}, False),
        ],
    )
    def test_the_rate_limit_discriminator(self, status, payload, expected):
        assert P._is_rate_limit(status, payload) is expected

    @pytest.mark.parametrize(
        "status,message",
        [
            (403, "API rate limit exceeded for user"),
            (403, "You have exceeded a secondary rate limit"),
            (403, "You have triggered an abuse detection mechanism"),
            (429, "Too Many Requests"),
        ],
    )
    def test_a_rate_limited_run_delete_soft_stops_and_keeps_earlier_deletions(
        self, gateway, monkeypatch, status, message
    ):
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        gw = gateway(
            {
                ("GET", "/actions/runs"): (
                    200,
                    {
                        "workflow_runs": [
                            _run(1, "completed", "2026-11-01T00:00:00Z"),
                            _run(2, "completed", "2026-11-02T00:00:00Z"),
                            _run(3, "completed", "2026-11-03T00:00:00Z"),
                        ]
                    },
                ),
                ("DELETE", "/actions/runs/2"): (status, {"message": message}),
            }
        )
        report = P.prune_runs("o/r", token="t", keep_days=7, apply=True, max_deletes=10)
        assert report["deleted"] == 1
        assert report["truncated"] is True
        assert report["rate_limited"] is True
        assert report["rate_limit_detail"] == f"HTTP {status}: {message}"
        assert report["failure_count"] == 0
        assert gw.deletes() == [
            "/repos/o/r/actions/runs/1",
            "/repos/o/r/actions/runs/2",
        ], "a rate-limited DELETE must stop the pass — run 3 is never attempted"
        assert not gw.deletes("/actions/runs/3")
        listings = [p for m, p in gw.calls if m == "GET" and "/actions/runs" in p]
        assert len(listings) == 1, "no further listing pages after the soft-stop"

    def test_a_rate_limited_run_sweep_exits_0_with_counters(self, gateway, monkeypatch, capsys):
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        gateway(
            {
                ("GET", "/actions/runs"): (
                    200,
                    {
                        "workflow_runs": [
                            _run(1, "completed", "2026-11-01T00:00:00Z"),
                            _run(2, "completed", "2026-11-02T00:00:00Z"),
                        ]
                    },
                ),
                ("DELETE", "/actions/runs/2"): (
                    403,
                    {"message": "API rate limit exceeded"},
                ),
            }
        )
        monkeypatch.setenv("GH_TOKEN", "t")
        rc = P.main(["--repo", "o/r", "--scope", "runs", "--apply", "--json"])
        assert rc == 0
        report = json.loads(capsys.readouterr().out)
        assert report["runs"]["deleted"] == 1
        assert report["runs"]["rate_limited"] is True

    def test_retry_exhaustion_on_a_rate_limited_delete_soft_stops_without_hammering(
        self, monkeypatch
    ):
        import contextlib
        import io
        import urllib.error

        sleeps: list[float] = []
        monkeypatch.setattr(P, "_SLEEP", lambda seconds: sleeps.append(seconds))
        delete_2 = {"n": 0}
        listings = {"n": 0}

        class _Resp:
            def __init__(self, status, payload):
                self.status = status
                self._body = json.dumps(payload).encode()

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            url = req.full_url
            if "/pulls" in url:
                return _Resp(200, [])
            if req.get_method() == "DELETE":
                if url.endswith("/2"):
                    delete_2["n"] += 1
                    raise urllib.error.HTTPError(
                        url,
                        403,
                        "Forbidden",
                        {},
                        io.BytesIO(b'{"message": "API rate limit exceeded"}'),
                    )
                return _Resp(204, {})
            if "/actions/runs" in url:
                listings["n"] += 1
            return _Resp(
                200,
                {
                    "workflow_runs": [
                        _run(1, "completed", "2026-11-01T00:00:00Z"),
                        _run(2, "completed", "2026-11-02T00:00:00Z"),
                    ]
                },
            )

        monkeypatch.setattr(P.urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setenv("GH_TOKEN", "t")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            rc = P.main(["--repo", "o/r", "--scope", "runs", "--apply", "--json"])
        assert rc == 0
        runs = json.loads(buffer.getvalue())["runs"]
        assert runs["deleted"] == 1
        assert runs["failure_count"] == 0
        assert runs["rate_limited"] is True and runs["truncated"] is True
        assert "403" in runs["rate_limit_detail"]
        assert "rate limit" in runs["rate_limit_detail"]
        assert delete_2["n"] == 3, "2 retries + the original attempt, then soft-stop"
        assert sleeps.count(60.0) == 2
        assert listings["n"] == 1, "no further listing pages after the soft-stop"

    @pytest.mark.parametrize(
        "status,message",
        [
            (403, "Resource not accessible by integration"),
            (403, "forbidden"),
            (409, "conflict"),
            (422, "Validation Failed"),
            (500, "server error"),
        ],
    )
    def test_a_non_rate_limit_run_delete_refusal_still_fails(
        self, gateway, monkeypatch, status, message
    ):
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        gateway(
            {
                ("GET", "/actions/runs"): (
                    200,
                    {"workflow_runs": [_run(1, "completed", "2026-11-01T00:00:00Z")]},
                ),
                ("DELETE", "/actions/runs/1"): (status, {"message": message}),
            }
        )
        report = P.prune_runs("o/r", token="t", keep_days=7, apply=True)
        assert report["failure_count"] == 1
        assert report["rate_limited"] is False
        assert report["rate_limit_detail"] is None
        assert report["failures"] == [{"run": 1, "status": status, "message": message}]

    def test_a_refused_run_delete_still_exits_1(self, gateway, monkeypatch, capsys):
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        gateway(
            {
                ("GET", "/actions/runs"): (
                    200,
                    {"workflow_runs": [_run(1, "completed", "2026-11-01T00:00:00Z")]},
                ),
                ("DELETE", "/actions/runs/1"): (403, {"message": "forbidden"}),
            }
        )
        monkeypatch.setenv("GH_TOKEN", "t")
        rc = P.main(["--repo", "o/r", "--scope", "runs", "--apply", "--json"])
        assert rc == 1
        report = json.loads(capsys.readouterr().out)
        assert report["runs"]["rate_limited"] is False
        assert report["runs"]["failure_count"] == 1

    def test_a_rate_limited_cache_delete_soft_stops(self, gateway, monkeypatch):
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        entries = [
            _cache(1, "big", 6 * 1024**3, OLD),
            _cache(2, "mid", 5 * 1024**3, OLD),
        ]
        gw = gateway(
            {
                ("GET", "/actions/cache/usage"): (
                    200,
                    {"active_caches_size_in_bytes": 11 * 1024**3, "active_caches_count": 3},
                ),
                ("GET", "/actions/caches"): (200, {"actions_caches": entries}),
                ("DELETE", "/actions/caches/2"): (
                    403,
                    {"message": "API rate limit exceeded"},
                ),
            }
        )
        report = P.prune_caches("o/r", token="t", apply=True, target_bytes=1, keep_min=1)
        assert report["evicted"] == 1
        assert report["truncated"] is True
        assert report["rate_limited"] is True
        assert report["rate_limit_detail"] == "HTTP 403: API rate limit exceeded"
        assert report["failure_count"] == 0
        assert gw.deletes("/actions/caches/") == [
            "/repos/o/r/actions/caches/1",
            "/repos/o/r/actions/caches/2",
        ]

    def test_a_non_rate_limit_cache_delete_refusal_still_fails(self, gateway, monkeypatch):
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        gateway(
            {
                ("GET", "/actions/cache/usage"): (
                    200,
                    {"active_caches_size_in_bytes": 11 * 1024**3, "active_caches_count": 3},
                ),
                ("GET", "/actions/caches"): (
                    200,
                    {"actions_caches": [_cache(1, "big", 6 * 1024**3, OLD)]},
                ),
                ("DELETE", "/actions/caches/1"): (409, {"message": "conflict"}),
            }
        )
        report = P.prune_caches("o/r", token="t", apply=True, target_bytes=1, keep_min=1)
        assert report["evicted"] == 0
        assert report["failure_count"] == 1
        assert report["rate_limited"] is False
        assert report["truncated"] is False
        assert report["failures"][0]["status"] == 409

    def _pkg_version(self, vid, created):
        return {"id": vid, "created_at": created, "metadata": {"container": {"tags": []}}}

    def test_a_rate_limited_package_delete_soft_stops(self, gateway, monkeypatch):
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        versions = [
            self._pkg_version(1, "2026-12-10T00:00:00Z"),
            self._pkg_version(2, "2026-12-09T00:00:00Z"),
            self._pkg_version(3, "2026-12-08T00:00:00Z"),
        ]
        gw = gateway(
            {
                ("GET", "/packages/container/img/versions"): (200, versions),
                ("DELETE", "/versions/2"): (429, {"message": "Too Many Requests"}),
            }
        )
        report = P.prune_packages("o/r", token="t", packages=["img"], keep=1, apply=True)
        entry = report["packages"][0]
        assert report["rate_limited"] is True
        assert report["truncated"] is True
        assert report["rate_limit_detail"] == "HTTP 429: Too Many Requests"
        assert report["failure_count"] == 0
        assert entry["failure_count"] == 0
        assert entry["status"] == "rate_limited"
        assert entry["deleted"] == 0
        assert gw.deletes("/versions/") == ["/users/o/packages/container/img/versions/2"]

    def test_a_package_failure_before_rate_limit_is_not_masked(self, gateway, monkeypatch):
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        versions = [
            self._pkg_version(1, "2026-12-10T00:00:00Z"),
            self._pkg_version(2, "2026-12-09T00:00:00Z"),
            self._pkg_version(3, "2026-12-08T00:00:00Z"),
        ]
        gw = gateway(
            {
                ("GET", "/packages/container/img/versions"): (200, versions),
                ("DELETE", "/versions/2"): (403, {"message": "forbidden"}),
                ("DELETE", "/versions/3"): (429, {"message": "Too Many Requests"}),
            }
        )
        report = P.prune_packages("o/r", token="t", packages=["img"], keep=1, apply=True)
        entry = report["packages"][0]
        assert report["rate_limited"] is True
        assert report["failure_count"] == 1
        assert entry["failure_count"] == 1
        assert entry["status"] == "failed(1)", "a real refusal must not be masked as rate_limited"
        assert len(gw.deletes("/versions/")) == 2

    def test_emit_marks_rate_limited_scopes(self, capsys):
        P._emit(
            {
                "runs": {
                    "cutoff": "c",
                    "keep_days": 7,
                    "examined": 1,
                    "deleted": 0,
                    "dry_run": False,
                    "skipped_incomplete": 0,
                    "truncated": True,
                    "rate_limited": True,
                },
                "caches": {
                    "usage_bytes": 1,
                    "target_bytes": 1,
                    "over_by_bytes": 0,
                    "evicted": 0,
                    "freed_bytes": 0,
                    "dry_run": False,
                    "under_target": False,
                    "truncated": True,
                    "rate_limited": True,
                },
                "packages": {
                    "dry_run": False,
                    "rate_limited": True,
                    "rate_limit_detail": "HTTP 429: Too Many Requests",
                    "truncated": True,
                    "packages": [
                        {
                            "package": "img",
                            "versions": 1,
                            "deleted": 0,
                            "status": "rate_limited",
                        }
                    ],
                },
            }
        )
        out = capsys.readouterr().out
        assert out.count("RATE LIMITED") >= 3, out

    def test_json_mode_writes_failure_diagnostics_to_stderr(self, gateway, monkeypatch, capsys):
        monkeypatch.setattr(P, "_pace", lambda deadline=None: None)
        gateway(
            {
                ("GET", "/actions/cache/usage"): (
                    200,
                    {"active_caches_size_in_bytes": 11 * 1024**3, "active_caches_count": 3},
                ),
                ("GET", "/actions/caches"): (
                    200,
                    {"actions_caches": [_cache(1, "big", 5 * 1024**3, OLD)]},
                ),
                ("DELETE", "/actions/caches/1"): (409, {"message": "conflict"}),
            }
        )
        monkeypatch.setenv("GH_TOKEN", "t")
        rc = P.main(
            [
                "--repo",
                "o/r",
                "--scope",
                "caches",
                "--apply",
                "--cache-target-bytes",
                "1",
                "--cache-keep-min",
                "1",
                "--json",
            ]
        )
        captured = capsys.readouterr()
        assert rc == 1
        report = json.loads(captured.out)
        assert report["caches"]["failure_count"] == 1
        assert "FAILED caches" in captured.err
        assert "HTTP 409" in captured.err and "conflict" in captured.err

    def test_json_mode_writes_unmeasured_diagnostics_to_stderr(self, gateway, monkeypatch, capsys):
        gateway({("GET", "/actions/cache/usage"): (403, {"message": "needs read:packages"})})
        monkeypatch.setenv("GH_TOKEN", "t")
        rc = P.main(["--repo", "o/r", "--scope", "caches", "--json"])
        captured = capsys.readouterr()
        assert rc == 3
        report = json.loads(captured.out)
        assert "caches" in report["unmeasured"]
        assert "UNMEASURED caches" in captured.err
        assert "HTTP 403" in captured.err and "needs read:packages" in captured.err


class TestDefaultCapAndWorkflowDiagnostics:
    def test_default_max_deletes_is_300_everywhere(self):
        assert P.DEFAULT_MAX_DELETES == 300
        doc = yaml.safe_load(RETENTION_WORKFLOW.read_text(encoding="utf-8"))
        triggers = doc[True]
        assert triggers["workflow_dispatch"]["inputs"]["max_deletes"]["default"] == "300"
        steps = doc["jobs"]["prune"]["steps"]
        prune = next(s for s in steps if "ci_storage_prune" in str(s.get("run") or ""))
        expr = str((prune.get("env") or {}).get("MAX_DELETES") or "")
        assert "'300'" in expr
        docs = (ROOT / "docs" / "ops" / "ci-storage-retention.md").read_text(encoding="utf-8")
        assert "--max-deletes 300" in docs

    def test_the_workflow_surfaces_failures_to_job_logs_and_checks_rate_limited_first(self):
        body = RETENTION_WORKFLOW.read_text(encoding="utf-8")
        case_at = body.index('case "$rc" in')
        before = body[:case_at]
        assert 'if [ "$rc" -ne 0 ]; then' in before
        assert "head -40 prune-report.err >&2" in before
        assert "prune-report.json" in before
        assert "FAILED {scope}" in before
        assert "UNMEASURED {scope}" in before
        doc = yaml.safe_load(body)
        steps = doc["jobs"]["prune"]["steps"]
        verdict = next(s for s in steps if s.get("name") == "Assert the sweep reported a verdict")
        script = verdict["run"]
        assert "rate_limited={runs.get('rate_limited')}" in script
        rate_at = script.index('if runs.get("rate_limited"):')
        deadline_at = script.index('elif runs.get("deadline_hit"):')
        truncated_at = script.index('elif runs.get("truncated"):')
        assert rate_at < truncated_at
        assert deadline_at < truncated_at
        assert 'if caches.get("rate_limited"):' in script
