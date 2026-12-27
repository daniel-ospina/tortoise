"""Standing guard for the external integration monitors (#4377).

``.github/workflows/external-monitors.yml`` drives one stdlib-only script,
``.github/scripts/external-monitors.py``, on a daily cron:

* ``email-key`` — ``GET https://api.resend.com/domains`` with the hosted
  ``RESEND_API_KEY``; 2xx or 401 ``restricted_api_key`` = key accepted,
  401 other / 403 = refused. Sends NO email.
* ``blog`` — the deployed public site + blog contract between deploys (site
  root, blog SSR index, an article's JSON-LD, feed, sitemap, robots.txt's
  advertised sitemap).

The monitor is a workflow, so this file pins the wiring by EXECUTION where
execution is possible (the probe steps' own shell bodies against a stub
``python3``; the script itself against a local stub HTTP server) and by CONTENT
where it is not (cron, dedupe title, substrate, resolve arm).

⛔ The load-bearing wiring assertion is that a failing probe cannot read GREEN:
GitHub's default shell is ``bash -e {0}`` (no ``pipefail``), so a bare
``python3 … | tee`` would surface ``tee``'s exit code and the failure arm would
never run.
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "external-monitors.yml"
SCRIPT = REPO_ROOT / ".github" / "scripts" / "external-monitors.py"


def _workflow() -> dict:
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8").replace("\non:\n", "\n'on':\n"))
    return raw


def _triggers() -> dict:
    return _workflow()["on"]


def _job(name: str) -> dict:
    return _workflow()["jobs"][name]


def _step(job: dict, predicate) -> dict:
    matches = [s for s in job["steps"] if predicate(s)]
    assert len(matches) == 1, f"expected exactly one matching step, got {len(matches)}"
    return matches[0]


def _module():
    spec = importlib.util.spec_from_file_location("_external_monitors_4377", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _StubServer:
    """Tiny local HTTP server returning canned responses and recording requests."""

    def __init__(self, routes: dict[str, tuple]):
        self.routes = routes
        self.requests: list[tuple[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                outer.requests.append(("GET", self.path))
                route = outer.routes.get(self.path, (404, "text/plain", "nope"))
                status, ctype, body = route[0], route[1], route[2]
                headers = route[3] if len(route) > 3 else {}
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body.encode())

            do_POST = do_GET

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _run_script(args: list[str], env_extra: dict[str, str] | None = None):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/tmp",
        "RESEND_API_KEY": "",
    }
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
    )


# ── workflow wiring ──────────────────────────────────────────────────────────
def test_workflow_is_scheduled_dispatchable_and_serialised() -> None:
    triggers = _triggers()
    assert [t["cron"] for t in triggers["schedule"]], "a monitor nothing triggers is not a monitor"
    assert "workflow_dispatch" in triggers
    conc = _workflow()["concurrency"]
    assert conc["group"] and conc["cancel-in-progress"] is False


@pytest.mark.parametrize("job_name, verb, secret", [
    ("email-key", "email-key", "RESEND_API_KEY"),
    ("blog", "blog", None),
])
def test_each_job_schedules_the_script_files_and_resolves_one_dedupe_title(
    job_name: str, verb: str, secret: str | None,
) -> None:
    job = _job(job_name)
    probe = _step(job, lambda s: s.get("id") == "probe")
    assert f"external-monitors.py {verb}" in probe["run"]
    assert "set -o pipefail" in probe["run"], (
        "without pipefail a failing probe piped into tee exits 0 (GitHub's default "
        "bash -e has no pipefail) and the failure arm never runs"
    )
    if secret:
        assert f"secrets.{secret}" in probe["env"][secret], (
            "the probe needs its credential in env, not run text"
        )
    # runner tool contract + auto-file/resolve substrate
    assert any("runner-tools.sh ensure gh jq" in (s.get("run") or "") for s in job["steps"])
    file_step = _step(job, lambda s: "auto-file-issue.sh file" in (s.get("run") or ""))
    assert "--title \"$MONITOR_TITLE\"" in file_step["run"]
    resolve_step = _step(job, lambda s: "auto-file-issue.sh resolve" in (s.get("run") or ""))
    assert resolve_step.get("if") == "success()"
    for step in (file_step, resolve_step):
        assert step["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    title = job["env"]["MONITOR_TITLE"]
    assert "run_id" not in title and "github.run" not in title, "a volatile title files a duplicate every run"


# ── the script ───────────────────────────────────────────────────────────────
def test_blog_probe_green_on_a_complete_site_and_red_naming_the_break() -> None:
    module = _module()
    base_routes = lambda base: {  # noqa: E731
        "/": (200, "text/html", "<html>site</html>"),
        "/blog": (200, "text/html",
                  '<title>Blog</title><link rel="canonical" href="/blog">'
                  '<a href="/blog/hello-world">'),
        "/blog/hello-world": (200, "text/html", '<script type="application/ld+json">{}</script>'),
        "/blog/feed.xml": (200, "application/rss+xml", "<rss><channel></channel></rss>"),
        "/blog/sitemap.xml": (200, "application/xml",
                              '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                              f"<url><loc>{base}/blog</loc></url></urlset>"),
        "/robots.txt": (200, "text/plain", "Sitemap: https://premiselabs.co/sitemap.xml"),
        "/sitemap.xml": (200, "application/xml", '<sitemapindex xmlns="x"></sitemapindex>'),
    }
    probe = module.probe_blog
    # green
    with _StubServer({}) as srv:
        srv.routes.update(base_routes(srv.base))
        result = probe(srv.base, timeout=5)
    assert result.failures == [], result.failures
    # red: the feed breaks, and the failure names the feed
    with _StubServer({}) as srv:
        routes = base_routes(srv.base)
        routes["/blog/feed.xml"] = (500, "text/plain", "boom")
        srv.routes.update(routes)
        result = probe(srv.base, timeout=5)
    assert any(f.startswith("blog-feed") for f in result.failures), result.failures
    # the real empty-state index is a pass
    with _StubServer({}) as srv:
        routes = base_routes(srv.base)
        routes["/blog"] = (200, "text/html",
                           '<title>Blog</title><link rel="canonical" href="/blog">'
                           '<div class="empty">No posts yet — the first one is being written.</div>')
        srv.routes.update(routes)
        result = probe(srv.base, timeout=5)
    assert result.failures == [], result.failures
    # red: the index markup drifts away from article links (not the empty state)
    with _StubServer({}) as srv:
        routes = base_routes(srv.base)
        routes["/blog"] = (200, "text/html",
                           '<title>Blog</title><link rel="canonical" href="/blog">'
                           '<a href="/notes/hello">')
        srv.routes.update(routes)
        result = probe(srv.base, timeout=5)
    assert any(f.startswith("blog-article") for f in result.failures), result.failures
    # red: index fetch fails; blog-article must not be recorded as a pass
    with _StubServer({}) as srv:
        routes = base_routes(srv.base)
        routes["/blog"] = (500, "text/plain", "boom")
        srv.routes.update(routes)
        result = probe(srv.base, timeout=5)
    assert any(f.startswith("blog-index") for f in result.failures), result.failures
    assert not any(c["check"] == "blog-article" for c in result.checks), result.checks
    # red: a 301 on the canonical blog index is drift, not a pass
    with _StubServer({}) as srv:
        routes = base_routes(srv.base)
        routes["/blog-moved"] = routes["/blog"]
        routes["/blog"] = (301, "text/html", "", {"Location": "/blog-moved"})
        srv.routes.update(routes)
        result = probe(srv.base, timeout=5)
    assert any(f.startswith("blog-index") and "301" in f for f in result.failures), result.failures


def test_email_key_probe_sends_no_email_and_grades_refusal() -> None:
    module = _module()
    with _StubServer({}) as srv:
        srv.routes["/domains?limit=1"] = (200, "application/json", '{"data":[{"id":"d"}]}')
        result = module.probe_email_key("re_test", f"{srv.base}/domains?limit=1", timeout=5)
        assert result.failures == [], result.failures
        assert srv.requests == [("GET", "/domains?limit=1")], "the probe must only GET — no email is sent"
        # a sending-access key is VALID: Resend answers 401 restricted_api_key on a
        # management endpoint (the hosted key is sending-restricted)
        srv.routes["/domains?limit=1"] = (
            401, "application/json",
            '{"statusCode":401,"name":"restricted_api_key",'
            '"message":"This API key is restricted to only send emails."}')
        result = module.probe_email_key("re_sending", f"{srv.base}/domains?limit=1", timeout=5)
        assert result.failures == [], result.failures
        # the same name on 403 means the key is inactive and stays a refusal
        srv.routes["/domains?limit=1"] = (
            403, "application/json",
            '{"statusCode":403,"name":"restricted_api_key",'
            '"message":"This API key is restricted to only send emails."}')
        result = module.probe_email_key("re_inactive", f"{srv.base}/domains?limit=1", timeout=5)
        assert any("refused" in f for f in result.failures), result.failures
        # a revoked key is refused (401 validation_error) and the failure names the refusal
        srv.routes["/domains?limit=1"] = (
            401, "application/json",
            '{"statusCode":401,"name":"validation_error","message":"API key is invalid"}')
        result = module.probe_email_key("re_revoked", f"{srv.base}/domains?limit=1", timeout=5)
        assert any("refused" in f for f in result.failures), result.failures
        assert any("validation_error" in f for f in result.failures), result.failures
    # a missing secret fails before any request is attempted
    result = module.probe_email_key("", "http://127.0.0.1:1/domains", timeout=1)
    assert any("RESEND_API_KEY is not set" in f for f in result.failures), result.failures
    # a malformed secret must not echo the key into the failure detail (the
    # workflow posts it in a public issue)
    bad_key = "re_secret_key\nINJECTED"
    result = module.probe_email_key(bad_key, "http://127.0.0.1:1/domains", timeout=1)
    detail = " ".join(result.failures)
    assert result.failures and "re_secret_key" not in detail and "INJECTED" not in detail, detail


def test_cli_exit_code_and_metadata_only_output() -> None:
    with _StubServer({}) as srv:
        srv.routes["/domains?limit=1"] = (200, "application/json", '{"data":[]}')
        proc = _run_script(
            ["email-key", "--resend-url", f"{srv.base}/domains?limit=1",
             "--attempts", "1", "--sleep", "0"],
            {"RESEND_API_KEY": "re_secret_value"},
        )
    assert proc.returncode == 0, proc.stderr
    assert "re_secret_value" not in proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[0])["ok"] is True


# ── the false-green guard: a failing probe cannot read green ────────────────
@pytest.mark.parametrize("job_name", ["email-key", "blog"])
def test_a_failing_probe_step_cannot_read_green(job_name: str, tmp_path: Path) -> None:
    body = _step(_job(job_name), lambda s: s.get("id") == "probe")["run"]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "python3"
    stub.write_text("#!/bin/sh\necho 'stub probe fails'\nexit 1\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    step = tmp_path / "step.sh"
    step.write_text(body, encoding="utf-8")
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": "/tmp", "RUNNER_TEMP": str(tmp_path)}
    proc = subprocess.run(
        ["bash", "-e", str(step)], capture_output=True, text=True, env=env, cwd=str(tmp_path)
    )
    assert proc.returncode != 0, (
        "the probe step exited 0 with a failing probe — a bare `| tee` swallowed the "
        "exit code (GitHub's default shell has no pipefail) and the failure arm never ran"
    )
