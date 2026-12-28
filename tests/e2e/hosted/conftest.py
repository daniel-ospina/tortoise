"""Shared substrate for the hosted-platform E2E suite (#303 — 12 detailed cases).

Boots the REAL deployment artifact — `uvicorn tortoise.hosted_api:app` as a
subprocess on embedded FalkorDBLite (registry control plane) — and drives the
full customer journey over real HTTP with pytest-playwright APIRequestContext.

Run modes (RUN_LEGAL_E2E precedent, tests/e2e/test_signup_form_safety_e2e.py):

  RUN_HOSTED_E2E=1 python -m pytest tests/e2e/hosted/ -q -rs
      Local hermetic mode (CI default): the fixture boots the server.

  E2E_BASE_URL=https://staging.example.co ALLOW_PROD=1 RUN_HOSTED_E2E=1 ...
      Remote mode: no server boot; cases whose local-only seams don't apply
      (backup memory storage, selfhost daemon, register-budget and
      webhook-secret legs) skip per-test. ANY non-loopback target requires
      ALLOW_PROD=1 regardless of scheme — an http:// tunnel fronting prod
      is still prod (signup-safety precedent).

Every test module MUST call `skip_unless_hosted_e2e()` at import time so an
unconfigured environment skips gracefully with a clear message.

Env contract for the local server (see plan docs/plans/2026-08-12-303-hosted-e2e-suite.md):
  TORTOISE_DB_PATH (absolute), TORTOISE_CONTROL_PLANE=registry,
  SUPABASE_URL=<local JWKS mock>, TORTOISE_SECRET_PEPPER, FASTAPI_INTERNAL_KEY,
  RATE_LIMIT_DISABLED=1, TORTOISE_SESSION_LLM_MOCK=1 (#822 test seam —
  offline MockModel LLM extraction; the regex mode knob is removed),
  TORTOISE_BACKUP_KEY (base64 32B), TORTOISE_BACKUP_STORAGE=memory (#303 seam),
  BACKUP_WATCHER_DISABLED=1, TORTOISE_PRICING_PATH=<fixture>,
  STRIPE_WEBHOOK_SECRET + STRIPE_PRICE_IDS (local catalog — zero Stripe network),
  GITHUB_CLIENT_ID (no secret → token exchange stays gated).

The pytest process NEVER opens the server's DB file (redislite single-writer
hazard, tests/conftest.py) — every assertion goes over HTTP.
"""
from __future__ import annotations

import base64
import hashlib
import hmac as hmac_mod
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PRICING_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pricing-e2e.json"

WEBHOOK_SECRET = "whsec_e2e_local_303"
INTERNAL_KEY = "e2e-internal-key-303"
SECRET_PEPPER = "e2e-static-pepper-303"
PRICE_IDS = {
    "pro": {"monthly": "price_e2e_pro_monthly", "annual": "price_e2e_pro_annual"},
    "team": {"monthly": "price_e2e_team_monthly", "annual": "price_e2e_team_annual"},
    "e2e_small": {"monthly": "price_e2e_small_monthly", "annual": "price_e2e_small_annual"},
}

SUITE_ID = uuid.uuid4().hex[:8]


# ── Gating ───────────────────────────────────────────────────────────────────

def _gate_reason() -> str | None:
    """None = run; str = skip reason (clear message per #303 requirement).

    RUN_HOSTED_E2E=1 is ALWAYS required (RUN_LEGAL_E2E opt-in discipline);
    E2E_BASE_URL selects the target (default: fixture-booted local server)."""
    if not os.environ.get("RUN_HOSTED_E2E"):
        return ("hosted E2E suite: opt-in via RUN_HOSTED_E2E=1 (local hermetic "
                "server, or with E2E_BASE_URL=<url> for remote mode; "
                "non-loopback targets also need ALLOW_PROD=1)")
    url = os.environ.get("E2E_BASE_URL", "").strip()
    if url:
        # #303 (review r2): require ALLOW_PROD for ANY non-loopback target
        # regardless of scheme/case — an http:// (or HTTPS://) live
        # deployment or tunnel fronting prod must not slip past the gate.
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
        if host not in ("localhost", "127.0.0.1", "::1") \
                and os.environ.get("ALLOW_PROD") != "1":
            return ("hosted E2E: E2E_BASE_URL is non-loopback — set "
                    "ALLOW_PROD=1 to run against a live/staging deployment")
    return None


GATE_REASON = _gate_reason()


def skip_unless_hosted_e2e() -> None:
    """Module-level gate — call at import time in every test module."""
    if GATE_REASON:
        # Visible even in -q collection (requirement: clear skip message).
        print(f"\n[hosted-e2e] {GATE_REASON}", file=sys.stderr)
        pytest.skip(GATE_REASON, allow_module_level=True)


def is_remote_mode() -> bool:
    return bool(os.environ.get("E2E_BASE_URL", "").strip())


def pytest_collection_modifyitems(config, items):
    # #4387: remote-mode runs drive a deployed target over `urllib.request`,
    # so mark ONLY this hosted suite's items live-by-design for the suite egress
    # guard. Local mode stays unmarked; its loopback calls are delegated by the
    # guard anyway. The hook sees the whole session's items, so scope by path.
    if GATE_REASON or not is_remote_mode():
        return
    hosted_root = Path(__file__).resolve().parent
    marker = pytest.mark.integration
    for item in items:
        if Path(str(item.path)).resolve().is_relative_to(hosted_root):
            item.add_marker(marker)


# ── JWKS mock + session JWT mint (session-auth endpoints, E2E-6/8-D) ─────────


class _JWKSKeys:
    """EC keypair + JWKS document (cryptography — ES256, matching real
    Supabase signing; #1460: the harness previously minted RSA/RS256, which
    is why the ES256 breakage shipped green)."""

    def __init__(self) -> None:
        from tests._session_jwt_utils import build_ec_jwks, make_ec_keypair

        self.kid = "e2e-jwk-303"
        self.private_key, pub = make_ec_keypair()
        self.jwks = build_ec_jwks(pub, self.kid)

    def mint(self, supabase_url: str, user_id: str, email: str | None = None,
             ttl_s: int = 3600) -> str:
        from tests._session_jwt_utils import mint_es256_token

        now = int(time.time())
        payload = {
            "iss": f"{supabase_url.rstrip('/')}/auth/v1",
            "aud": "authenticated",
            "sub": user_id,
            "email": email or f"{user_id[:12]}@e2e.premise-labs.dev",
            "auth_time": now,
            "iat": now,
            "exp": now + ttl_s,
        }
        return mint_es256_token(self.private_key, self.kid, payload,
                                iss=payload["iss"])


class _JWKSHandler(BaseHTTPRequestHandler):
    jwks_doc: bytes = b"{}"

    def do_GET(self):  # noqa: N802, RUF100
        if self.path == "/auth/v1/.well-known/jwks.json":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(self.jwks_doc)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):  # keep CI logs clean
        pass


def _start_jwks_server(keys: _JWKSKeys) -> tuple[HTTPServer, str]:
    handler = type("_BoundJWKSHandler", (_JWKSHandler,),
                   {"jwks_doc": json.dumps(keys.jwks).encode()})
    srv = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


# ── Server boot ──────────────────────────────────────────────────────────────

def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _live(msg: str) -> None:
    """Write a boot-progress heartbeat straight to real stderr (fd 2).

    #2108: the CI pytest step runs with --capture=sys (ci.yml), which wraps
    sys.stdout/sys.stderr but leaves fd 2 untouched — so os.write(2, ...)
    reaches the job log live. (Under pytest's DEFAULT fd capture, fd 2 is
    dup2-redirected into the capture buffer, which would swallow these
    heartbeats — keep the --capture=sys pairing.) Before this fix the job
    log showed ZERO output for the whole up-to-2-min boot phase: pytest -q
    dots sat in Python's block buffer on the tee pipe, and print() in
    fixture setup was captured — which read as a hang and invited premature
    cancels of healthy runs. A slow boot is now distinguishable from a real
    hang."""
    try:  # noqa: SIM105
        os.write(2, f"\n[hosted-e2e] {msg}\n".encode())
    except Exception:  # noqa: BLE001, RUF100 — never break the suite on a log hiccup
        pass


def _build_server_env(db_path: str, jwks_url: str, *, bare: bool) -> dict:
    """Explicit env contract — inherits the parent env, then applies the
    contract and SCRUBS vars that would silently flip server behavior
    (TORTOISE_DB_URI beats TORTOISE_DB_PATH in _make_sdk → a stale exported
    URI hangs the readiness poll; test_bridge_mcp documents the hazard)."""
    env = {**os.environ}
    # Blank (never pop) the vars that flip server mode/durability, AND the
    # bare-server unconfigured-contract vars: tortoise/mcp_server
    # ._load_dotenv runs in the fresh child interpreter (hosted_api imports
    # it at module scope) and refills only ABSENT keys from the repo .env —
    # a POPPED var is silently re-populated from a dev .env (TORTOISE_DB_URI
    # beats TORTOISE_DB_PATH in _make_sdk → the "hermetic" server targets
    # the dev DB), while an explicit "" blocks the refill (#303 review r2).
    # Non-bare servers re-set the Stripe/GitHub vars below; the bare server
    # keeps them blank for its unconfigured negatives (checkout/github 503).
    for var in ("TORTOISE_DB_URI", "FALKORDB_CLOUD_URI",
                "SUPABASE_SERVICE_KEY", "SUPABASE_SERVICE_ROLE_KEY",
                "SUPABASE_ANON_KEY", "GITHUB_CLIENT_SECRET",
                "STRIPE_SECRET_KEY", "TORTOISE_BACKUP_STORAGE",
                "STRIPE_WEBHOOK_SECRET", "STRIPE_PRICE_IDS",
                "GITHUB_CLIENT_ID"):
        env[var] = ""
    for var in ("TORTOISE_AUDIT_DSN",
                # #9548: the Postgres record's arming DSN. This harness runs the
                # FULL production app, and arming is presence-based — an inherited
                # value would make a "hermetic" e2e run write journal_event/point
                # rows into the REAL record. Blank (never popped) for the same
                # reason as the neighbours below, and because a shell that
                # already carries one (a sourced `.env`, a runbook step) has it
                # exported before pytest starts. ⚠️ Not `.env.example`: its
                # `TORTOISE_RECORD_DSN` line is a commented placeholder, so
                # following it does NOT export anything.
                "TORTOISE_RECORD_DSN",
                "RESEND_API_KEY", "BILLING_NOTIFY_TO",
                "POSTHOG_API_KEY", "POSTHOG_HOST", "TELEGRAM_BOT_TOKEN",
                "TELEGRAM_CHAT_ID", "DR_ISSUES_PAT", "R2_ACCOUNT_ID",
                "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET",
                # #303 (review r2): denylist scrub — parent-env secrets not
                # part of the server contract must not reach the child (it
                # runs the full production app code; inherited LLM keys flip
                # provider detection on). A full allowlist would be more
                # hermetic but risks dropping boot-required vars; blanking
                # the known secret families covers the realistic leak classes.
                "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "GEMINI_API_KEY",
                "OPENROUTER_API_KEY", "EXA_API_KEY", "PERPLEXITY_API_KEY",
                "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                "TURNSTILE_SECRET_KEY", "REGISTRY_STREAM_KEY",
                "CLOUDFLARE_API_TOKEN"):
        env[var] = "" 
    env |= {
        "TORTOISE_DB_PATH": db_path,
        "TORTOISE_CONTROL_PLANE": "registry",
        "SUPABASE_URL": jwks_url,
        "TORTOISE_SECRET_PEPPER": SECRET_PEPPER,
        "FASTAPI_INTERNAL_KEY": INTERNAL_KEY,
        "RATE_LIMIT_DISABLED": "1",
        "TORTOISE_SESSION_LLM_MOCK": "1",  # #822: offline MockModel LLM extraction
        "TORTOISE_BACKUP_KEY": base64.b64encode(os.urandom(32)).decode(),
        "TORTOISE_BACKUP_STORAGE": "memory",
        "BACKUP_WATCHER_DISABLED": "1",
        "TORTOISE_PRICING_PATH": str(PRICING_FIXTURE),
        # #14858: the local target is a TEST target, so the retention grace a
        # real deletion promises is 0 here. Two reasons, both about the suite
        # reclaiming what it minted: (a) a tenant deleted at teardown is
        # immediately PURGE-ELIGIBLE, so the org's graph (the default graph
        # cannot be dropped through `DELETE /v1/graphs/{id}` — that door 403s
        # on the default by design) is drop-able by the cascade instead of
        # waiting out a 168 h restore window; (b) it keeps `test_06`'s
        # delete-then-410 lifecycle honest on a target with no retention
        # promise to keep. NOT set for a live target — a real customer's
        # restore window is a product promise, not a test knob.
        "TORTOISE_TEAM_DELETE_GRACE_HOURS": "0",
    }
    if not bare:
        env |= {
            "STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET,
            # Dummy key so StripeClient() CONSTRUCTS for webhook signature
            # verification (it reads the key at __init__). Checkout is never
            # called with a valid price on this server (price validation 400s
            # before any Stripe network call), so the dummy can't leak to the
            # real Stripe API.
            "STRIPE_SECRET_KEY": "sk_test_e2e_dummy_303",
            "STRIPE_PRICE_IDS": json.dumps(PRICE_IDS),
            "GITHUB_CLIENT_ID": "e2e_client_id_303",
        }
    return env


class _ServerProc:
    def __init__(self, name: str, app: str, db_path: str, jwks_url: str,
                 *, bare: bool = False):
        self.name = name
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._log_path = Path(db_path).parent / f"{name}-uvicorn.log"
        env = _build_server_env(db_path, jwks_url, bare=bare)
        self._log_fh = open(self._log_path, "wb")  # noqa: SIM115
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", app,
             "--host", "127.0.0.1", "--port", str(self.port),
             "--log-level", "warning"],
            env=env, cwd=str(REPO_ROOT),
            stdout=self._log_fh, stderr=subprocess.STDOUT,
            # Own process group: the embedded redislite child dies with the
            # uvicorn parent on group kill (#176 orphan class).
            start_new_session=True,
        )

    def wait_ready(self, timeout_s: float = 60.0) -> None:
        import urllib.request

        start = time.time()
        deadline = start + timeout_s
        last_err = "no attempt"
        # #2108: heartbeat every ~10s so a slow-but-healthy boot is visible
        # in the CI log (see _live) instead of looking like a hang.
        next_beat = start + 10.0
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"{self.name} died during boot (rc={self.proc.returncode}):\n"
                    f"{self.stderr_tail()}")
            try:
                with urllib.request.urlopen(f"{self.base_url}/health/ready",
                                            timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception as e:  # noqa: BLE001, RUF100
                last_err = str(e)
            now = time.time()
            if now >= next_beat:
                _live(f"{self.name} still booting ({now - start:.0f}s) — "
                      f"/health/ready probe: {last_err}")
                next_beat = now + 10.0
            time.sleep(0.25)
        raise RuntimeError(
            f"{self.name} not ready after {timeout_s}s ({last_err}):\n"
            f"{self.stderr_tail()}")

    def stderr_tail(self, n: int = 40) -> str:
        try:
            lines = self._log_path.read_text(errors="replace").splitlines()
            return "\n".join(lines[-n:])
        except Exception:  # noqa: BLE001, RUF100
            return "(no log)"

    def stop(self) -> None:
        if self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    self.proc.kill()
                self.proc.wait(timeout=5)
        try:  # noqa: SIM105
            self._log_fh.close()
        except Exception:  # noqa: BLE001, RUF100
            pass


def _boot_with_retry(name: str, factory, attempts: int = 2):
    """Boot a server via factory() -> _ServerProc; retry on boot failure.

    Embedded FalkorDBLite version handshake is timing-sensitive under CPU
    contention (shared CI/dev machines) — a dead/slow boot is retried
    rather than failing the whole suite. Returns the live server.
    Emits live boot-progress heartbeats (#2108) — see _live()."""
    last_exc = None
    for attempt in range(1, attempts + 1):
        _live(f"booting {name} server (attempt {attempt}/{attempts})")
        server = factory()
        try:
            _live(f"{name} boot log: {server._log_path}")
            server.wait_ready()
            _live(f"{name} ready at {server.base_url}")
            return server
        except Exception as e:  # noqa: BLE001, RUF100
            last_exc = e
            server.stop()
            if attempt == attempts:
                break
    raise RuntimeError(f"server failed to boot after {attempts} attempts: {last_exc}")


# ── Session fixtures ─────────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def hosted_env():
    """The hosted platform under test: {base_url, remote, server?}.

    Remote mode (E2E_BASE_URL): no boot, no seams — cases skip per-test where
    local-only seams are required. Local mode: JWKS mock + uvicorn subprocess.
    """
    if GATE_REASON:
        pytest.skip(GATE_REASON)

    if is_remote_mode():
        yield {"base_url": os.environ["E2E_BASE_URL"].rstrip("/"), "remote": True,
               "server": None, "jwks": None, "supabase_url": None}
        return

    tmpdirs: list[str] = []
    _live("hosted_env: local mode — JWKS mock + hosted server boot "
          "(uvicorn log: <tmpdir>/hosted-uvicorn.log; boot retried on failure)")
    keys = _JWKSKeys()
    jwks_srv, jwks_url = _start_jwks_server(keys)

    def _mk_hosted() -> "_ServerProc":  # noqa: UP037
        # Fresh DB dir PER ATTEMPT — a partial redislite init must not
        # poison the retry (test_12 selfhost precedent, #176).
        d = tempfile.mkdtemp(prefix="tortoise_hosted_e2e_")
        tmpdirs.append(d)
        return _ServerProc("hosted", "tortoise.hosted_api:app",
                           os.path.join(d, "hosted.db"), jwks_url)

    try:
        server = _boot_with_retry("hosted", _mk_hosted)
    except Exception:
        jwks_srv.shutdown()
        raise
    yield {"base_url": server.base_url, "remote": False, "server": server,
           "jwks": keys, "supabase_url": jwks_url}
    server.stop()
    jwks_srv.shutdown()
    for d in tmpdirs:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(scope="session")
def bare_hosted_server(hosted_env):
    """Minimal-env second server (no Stripe/GitHub env) for unconfigured
    negatives: checkout → 503, webhook → 500, github connect → 503.
    Remote mode: skip (can't boot a bare prod variant)."""
    if hosted_env["remote"]:
        pytest.skip("bare server is local-only (hermetic negatives)")
    tmpdirs: list[str] = []
    _live("bare_hosted_server: local mode — JWKS mock + bare server boot")
    keys = _JWKSKeys()
    jwks_srv, jwks_url = _start_jwks_server(keys)

    def _mk_bare() -> "_ServerProc":  # noqa: UP037
        d = tempfile.mkdtemp(prefix="tortoise_hosted_e2e_bare_")
        tmpdirs.append(d)
        return _ServerProc("bare", "tortoise.hosted_api:app",
                           os.path.join(d, "bare.db"), jwks_url, bare=True)

    try:
        server = _boot_with_retry("bare", _mk_bare)
    except Exception:
        jwks_srv.shutdown()
        raise
    yield server
    server.stop()
    jwks_srv.shutdown()
    for d in tmpdirs:
        shutil.rmtree(d, ignore_errors=True)


# ⛔ THE `api` FIXTURE'S PER-REQUEST BUDGET, SIZED FROM A MEASUREMENT (#11576). The
# point of the budget is to red a DEGRADED server without redding a SLOW RUNNER,
# so its floor is the slowest measured healthy **chain**, not a round number.
#
# ⚠️ What was measured is a CHAIN total, not a per-request time: `--durations`
# reports per-test CALL wall time, so every figure below is a whole test's
# sequence of requests. Until #11576's review (P3) this comment described the
# floor as the slowest healthy single request — naming a measurement nobody
# took — and a future budget would have been re-derived from it.
#
# Measured on the SAME tree (only docs/tests differed between the two runs):
#   green run 42704270992 @ 10638ca7 — `test_register_provisions_team_key_and_
#     first_point`'s whole 4-request chain (register -> /v1/team -> POST
#     /v1/points -> GET /v1/points) took 21.06s, and the suite 357.46s.
#   red run 42711667194 @ 9c64675 — the same suite took 532.67s (1.49x), and
#     POST /v1/points alone blew the old 30s budget; a 1.49x factor over 21.06s
#     is ~31.4s, i.e. the 30s budget sat INSIDE the observed variance band of a
#     healthy run. That is a false red on a required-shaped check, not a
#     degraded server.
# Both figures come from the run's `--durations` table (`gh run view --log` on the
# two run ids above, or the CI job's own summary): the slowest-durations block
# names the test and its call time, and the suite total is the run's last line.
# The red point is DERIVED (21.06 x 1.49), not measured per request — no artifact
# records a single request's duration.
# 60s is ~2x the observed red point. It is deliberately NOT unbounded: a real
# hang must still FAIL the job before its 15-minute cap — a job killed by its own
# timeout reports `cancelled`, which the merge rail treats as non-red, so an
# over-generous budget would convert a hang into a silent pass.
#
# SCOPE: this is the ONE budget this change moves. Eight other request sites in
# this suite keep their own hard-coded budgets and are untouched:
# `test_03_billing_upgrade.py` (3 sites), `test_09_github_integration.py` (2) and
# `test_13_claim.py` (2) at `timeout=10`, and `test_12_selfhost_migration.py` at
# a 45s deadline. They are cheap requests, far below the top durations in both
# runs, and are named here only so this comment is not read as "the whole suite
# is now above the variance band".
REQUEST_TIMEOUT_MS = 60_000


@pytest.fixture(scope="module")
def api(playwright, hosted_env):
    """Playwright APIRequestContext bound to the hosted base URL."""
    # See REQUEST_TIMEOUT_MS: fail fast when the server degrades instead of
    # hanging the suite, but above the measured headroom of a slow runner.
    ctx = playwright.request.new_context(base_url=hosted_env["base_url"],
                                         timeout=REQUEST_TIMEOUT_MS)
    yield ctx
    ctx.dispose()


@pytest.fixture(scope="session")
def session_jwt(hosted_env):
    """Mint Supabase-shaped session JWTs verified by the server's JWKS path."""
    if hosted_env["remote"]:
        pytest.skip("session JWT mint requires the local JWKS mock")

    def _mint(user_id: str | None = None, email: str | None = None,
              ttl_s: int = 3600) -> tuple[str, str]:
        uid = user_id or str(uuid.uuid4())
        return uid, hosted_env["jwks"].mint(hosted_env["supabase_url"], uid,
                                            email=email, ttl_s=ttl_s)

    return _mint


@pytest.fixture(scope="module")
def tenant_factory(api, hosted_env):
    # module scope (was session): a module-scoped `api` cannot feed a
    # session-scoped fixture (ScopeMismatch, #1721 review P0). Remote-mode
    # (E2E_BASE_URL + ALLOW_PROD=1) note: the 3/hr/IP register-limit pool is
    # now per-module instead of per-session — local hermetic mode (CI
    # default, limiter disabled) is unaffected; remote runs may need the
    # pool shared via a module-scoped hosted_env-only cache.
    """Disposable tenants via the public /v1/register surface.

    Local mode: fresh tenant per call (register limiter disabled). Remote
    mode: the server-side limit is 3/hr/IP — share a small pool instead.

    ⛔ EVERY TENANT IS DELETED IN THIS FIXTURE'S FINALISATION (#14858). There
    used to be no finalisation at all — `yield _register` — so a hosted-e2e
    run signed up real orgs and left them behind, per run, forever. The
    teardown runs on FAILED tests too (it is a fixture finaliser, not a
    test-body call), and it FAILS the test when it cannot prove the delete
    landed: a teardown that silently does nothing is the defect this closes.

    ⛔ NOT THE REAPER'S JOB. `tools/reap_empty_test_graphs.py` (#14565) is
    drift control for signups this suite never owned; it is not a test's
    teardown, and a skipped CI run is a silent cost.
    """
    created: list[dict] = []
    pool: list[dict] = []
    pool_idx = {"i": 0}

    # ⛔ DO NOT CREATE WHAT YOU CANNOT DESTROY (#14858). This fixture signs up a
    # REAL org, and its only possible owner is the `reg-<sha256(email.lower())>`
    # identity — a session that requires THIS deployment's JWKS signing key. On
    # a REMOTE target (`E2E_BASE_URL`) that key is not ours, so the finalisation
    # could not delete the org it just created: the run would report "red" on
    # every tenant-using module AND leave the orgs behind — red *and* leaking,
    # the worse of the two outcomes. Refusing to create is the only honest
    # option, and it matches the suite's own idiom for local-only seams
    # (`session_jwt`, the backup/selfhost legs, the `skipif(remote)` marks).
    # Set E2E_REMOTE_LEAK_ACK=1 to run anyway with the leak declared out loud.
    if not _can_tear_down(hosted_env):
        pytest.skip(
            f"remote target ({hosted_env['base_url']}): this suite cannot "
            f"authenticate `DELETE /v1/organizations/{{id}}` there (a "
            f"register-created org's owner is `reg-<sha256(email.lower())>`, whose "
            f"session needs the target's JWKS signing key), so signing up a "
            f"real org would leave it — and its graph — behind forever "
            f"(#14858). Refusing to create what cannot be torn down. Run the "
            f"suite against a harness-booted target, or add an owner-credential "
            f"seam; set E2E_REMOTE_LEAK_ACK=1 to accept the leak deliberately.")

    def _register(label: str) -> dict:
        # Remote mode: server-side register limit is 3/hr/IP — rotate a pool
        # of 3 shared tenants (pairwise-isolation tests skip in remote mode).
        # ⚠️ THE POOL AND THE TEARDOWN SHARE ONE SCOPE — that is what keeps a
        # teardown from revoking a key another test still uses. This fixture is
        # `scope="module"` (see the comment above), so `pool` spans the tests of
        # one module and the finaliser deletes only at the END of that module,
        # when no test can be handed a pooled tenant again. Splitting the two
        # scopes — a per-test teardown over a module-scoped pool — would delete
        # a tenant a later test re-uses, and its key would arrive revoked
        # (#14858 review 8).
        if hosted_env["remote"] and len(pool) >= 3:
            t = pool[pool_idx["i"] % 3]
            pool_idx["i"] += 1
            return t
        email = f"e2e-{SUITE_ID}-{label}-{uuid.uuid4().hex[:6]}@e2e.premise-labs.dev"
        # ⛔ RECORD THE INTENT BEFORE THE CALL. `/v1/register` sits inside
        # `WaitBoundMiddleware`, whose contract is that the HANDLER KEEPS RUNNING
        # and "the work may still complete on the server" — so a 504 (measured
        # repeatedly on this lane under load) can leave a real org + graph
        # behind while this fixture raises BEFORE recording it. The email is all
        # the teardown needs to find that org again: it mints the
        # `reg-<sha256(email.lower())>` session, lists the principal's orgs, and deletes
        # the match. Absence is success, so a call that truly never landed
        # reconciles to nothing (#14858 review 9).
        tenant = {"email": email, "api_key": None, "org_id": None,
                  "graph_name": None}
        created.append(tenant)
        r = api.post("/v1/register", data={"email": email, "password": "E2ePass-303-x"})
        assert r.status == 200, f"register failed: {r.status} {r.text()}"
        body = r.json()
        tenant |= {"api_key": body["api_key"], "org_id": body["org_id"],
                   "graph_name": body["graph_name"]}
        if hosted_env["remote"]:
            pool.append(tenant)
        return tenant

    yield _register
    _teardown_tenants(api, hosted_env, created)


def _can_tear_down(hosted_env: dict) -> bool:
    """Can this run authenticate the org-delete door at all? (#14858)

    The door (`DELETE /v1/organizations/{id}`) is owner-session-only, and a
    register-created org's owner is the deterministic per-email anchor
    ``reg-<sha256(email.lower())[:12]>``. That session is mintable only by
    whoever holds the target's JWKS signing key — the harness, in
    ``hosted_env``. A REMOTE target's key is not ours, so its orgs cannot be
    deleted from here; ``E2E_REMOTE_LEAK_ACK=1`` is the explicit opt-in that
    accepts the leak instead of skipping the whole run.
    """
    if hosted_env.get("jwks") is not None:
        return True
    return os.environ.get("E2E_REMOTE_LEAK_ACK") == "1"


@pytest.fixture
def leased_org(api, hosted_env):
    """Register an org OUTSIDE `tenant_factory` and still tear it down (#14858).

    Modules that register directly (onboarding journey, selfhost migration's
    duplicate-email leg) bypass `tenant_factory`'s ledger, so their orgs were
    never deleted — on a target whose store outlives the session that is six
    orgs and six graphs per run, from the very files whose subject is org
    creation (#14896). This gives them the same contract: one `created` list,
    torn down in the fixture's finalisation, and a refused delete FAILS the
    test rather than leaking.

    Returns ``register(label) -> (org_id, headers)`` so a body keeps its shape.
    """
    # ⛔ THE CREATE-SIDE REFUSAL APPLIES HERE TOO. `tenant_factory` skips a
    # target it cannot clean up; this fixture hands the SAME ledger to modules
    # that register inside a test body, so without the same guard it would sign
    # up orgs on a remote target that provably cannot delete them — five of them
    # from test_14 alone, with every test GREEN and every org surviving
    # (#14858 review 8). One rule, both doors.
    if not _can_tear_down(hosted_env):
        pytest.skip(
            f"remote target ({hosted_env['base_url']}): this suite cannot "
            f"authenticate `DELETE /v1/organizations/{{id}}` there, so "
            f"registering a real org would leave it — and its graph — behind "
            f"(#14858, leased_org). Refusing to create what cannot be torn "
            f"down; set E2E_REMOTE_LEAK_ACK=1 to accept the leak deliberately.")

    created: list[dict] = []

    def register(label: str, *, key_header: bool = True):
        """`register(label) -> (org_id, headers)`; `register.last` = last body."""
        email = (f"e2e-{SUITE_ID}-{label}-{uuid.uuid4().hex[:6]}"
                 f"@e2e.premise-labs.dev")
        # ⛔ INTENT FIRST (see `tenant_factory._register`): a withheld response
        # must not be able to hide an org from the ledger.
        tenant = {"email": email, "api_key": None, "org_id": None,
                  "graph_name": None}
        created.append(tenant)
        r = api.post("/v1/register", data={"email": email,
                                          "password": "E2ePass-303-x"})
        assert r.status == 200, f"register failed: {r.status} {r.text()}"
        body = r.json()
        tenant |= {"api_key": body["api_key"], "org_id": body["org_id"],
                   "graph_name": body["graph_name"]}
        headers = {"Authorization": f"Bearer {body['api_key']}"}
        # Expose the last registration (email included) for legs that must
        # re-submit the same address — the duplicate-email 409 case.
        register.last = {"email": email, **body}
        return (body["org_id"], headers) if key_header else body

    def provision(user_id: str, *, label: str = "prov"):
        """Lease an org minted through `/internal/provision` (#14858 r8).

        That door also creates an org (Team + APIKey + owner Membership owned by
        `user_id`), so it needs the same ledger — and its delete must
        authenticate as THAT principal, not as the register anchor.
        """
        org_id = f"e2e12p-{uuid.uuid4().hex[:10]}"
        # ⛔ INTENT FIRST — and here the org id is generated LOCALLY, so there is
        # no excuse for learning it only from a response that may never arrive.
        created.append({"email": None, "api_key": None, "org_id": org_id,
                        "graph_name": None, "owner_user_id": user_id})
        r = api.post("/internal/provision",
                     headers={"Authorization": f"Bearer {INTERNAL_KEY}"},
                     data={"org_id": org_id, "org_name": f"E2E12P {org_id[-6:]}",
                           "api_key_hash": "e2e:unused-placeholder-hash",
                           "created_by": user_id})
        assert r.status == 200, f"internal provision: {r.status} {r.text()}"
        return r.json()

    register.provision = provision
    yield register
    _teardown_tenants(api, hosted_env, created)


def _reconcile_unanswered(api, hosted_env: dict, t: dict) -> tuple[str | None, bool]:
    """Find the id of an org whose register call never returned one (#14858 r9).

    `/v1/register` runs inside `WaitBoundMiddleware`: on a 504 the handler KEEPS
    RUNNING and may well commit, so the org can exist while the fixture never
    saw its id. The email is generated before the call and recorded, so the
    recovery is deterministic: mint the `reg-<sha256(email.lower())>` session — the
    principal the product anchors the membership on — list that principal's
    orgs, and take the one whose NAME matches.

    ⛔ THE ROW KEY IS `org_name`, NOT `name`/`email`. `list_my_orgs` returns
    `{org_id, org_name, tier, role, subscription_status, graph_count,
    default_graph_id, suspended_at}` (hosted_api.py:31510-31522, the `out.append` row) — a matcher
    written against `name`/`email` is False for every row and the function can
    only ever return None, which re-opens the silent-no-op this helper exists to
    close (measured in review 9). The name is the email's local part, sanitised
    by `register_user` (`re.sub(r'[^a-zA-Z0-9_-]','-',…)[:48]`) — the harness
    emails contain only those characters, so the two agree.

    Returns ``(org_id | None, asked)``. ``asked`` distinguishes "I looked and
    there is nothing" (a call that never landed — nothing to do) from "I could
    not look" (no signer, or the listing failed — the org may exist and must be
    DECLARED rather than silently dropped).
    """
    from tests._org_teardown import register_identity

    email = t.get("email")
    if not email:
        return None, False
    if hosted_env.get("jwks") is None:
        return None, False  # cannot ask at all (remote, no owner credential)
    try:
        tok = hosted_env["jwks"].mint(
            hosted_env["supabase_url"], register_identity(email), email=email)
        r = api.get("/v1/organizations", headers={"Authorization": f"Bearer {tok}"})
        if r.status != 200:
            _live(f"teardown: could not list orgs to reconcile an unanswered "
                  f"register for {email} ({r.status}) (#14858)")
            return None, False
        # ⛔ MIRROR THE PRODUCT'S NAME DERIVATION EXACTLY. `register_user`
        # stores `re.sub(r'[^a-zA-Z0-9_-]','-', local_part)[:48]`
        # (hosted_api.py:19811), so comparing against the FULL local part
        # mis-classifies a committed org as "never landed" once the local part
        # exceeds 48 characters — the org and its graph then survive while the
        # run is green (#14858 review 10).
        wanted = re.sub(r"[^a-zA-Z0-9_-]", "-", email.split("@", 1)[0])[:48]
        for row in r.json() or []:
            # `list_my_orgs` does not filter soft-deleted orgs and its rows carry
            # no `deleted_at` key, so the skip below can never fire — kept only
            # so a future row that DOES carry it is honoured.
            if row.get("deleted_at"):
                continue
            if (row.get("org_name") == wanted or row.get("name") == wanted
                    or row.get("email") == email):
                return row.get("org_id") or row.get("id"), True
        return None, True  # asked, and the register never landed
    except Exception as exc:
        _live(f"teardown: could not reconcile an unanswered register for "
              f"{email} ({exc!r}) — its org (if it committed) is NOT being "
              f"deleted (#14858)")
        return None, False


def _teardown_tenants(api, hosted_env: dict, created: list[dict]) -> None:
    """Delete every org `tenant_factory` created, and PROVE each delete (#14858).

    The delete goes through the product's own door —
    ``DELETE /v1/organizations/{org_id}`` — which is owner-session-only. ⛔ It is
    a SOFT delete: it revokes keys, removes memberships and stamps
    ``deleted_at``; the org's graphs are dropped by ``_purge_deleted_orgs``
    (boot + hourly) once the grace has elapsed. So the door makes the graphs
    SOMETHING ELSE'S problem on a schedule — it does not make them gone now, and
    this docstring must not be read as "the graph is deleted". What the teardown
    can honestly assert is that the org is scheduled-and-not-live; the two
    paragraphs below state the boundary and why it suffices on the lanes that
    actually run this suite.

    Auth: a register call creates no Supabase user, so the org's only possible
    owner is the deterministic per-email anchor the product itself seeds the
    membership with (``reg-<sha256(email.lower())[:12]>`` — the same value
    ``hosted_api.register_user`` passes to ``provision_org`` as `p_identity`).
    The local harness owns the JWKS key, so it can mint that session; a REMOTE
    target's JWKS is not ours to sign with, which is why remote mode cannot
    authenticate this door — see the failure text below rather than a silent
    skip.

    ⛔ WHAT THE DOOR DOES — AND WHAT IT DOES NOT. `DELETE /v1/organizations/{id}`
    is a **soft** delete: it revokes keys, removes memberships and stamps
    ``deleted_at`` (+ the promised grace). The org's ROWS AND GRAPHS are
    hard-deleted by the retention sweep (``_purge_deleted_orgs``, boot + hourly),
    which is the product's retention promise — not something this fixture can
    collapse. So the teardown asserts the thing the door can actually promise:
    the org is **scheduled for deletion and no longer live** (202 + export →
    410). It does NOT assert "the graph is gone this second", because that
    would be a claim about the sweep, and the sweep is exactly the drift-control
    machinery the issue forbids using as a teardown.

    What makes this sufficient on the lane that actually runs: the harness boots
    its own server on a ``tempfile.mkdtemp`` DB (see ``hosted_env``), which is
    removed at session end — so on the CI/local lane the graphs cannot outlive
    the run at all. ``TORTOISE_TEAM_DELETE_GRACE_HOURS=0`` makes the same
    teardown correct for a harness-booted target whose store outlives the
    session, so nothing waits out a 168 h restore window there either.

    Raises ``pytest.fail`` when any delete is refused or the org is still
    resolvable afterwards. WHERE pytest REPORTS it depends on the caller:
    ``tenant_factory`` is module scoped, so a leak there is attributed to the
    last test in the module that requested the fixture; ``leased_org`` is
    function scoped, so its leaks land on the test that registered.
    """
    if not created:
        return
    from tests._org_teardown import register_identity

    failures: list[str] = []
    for t in created:
        org_id = t["org_id"]
        if org_id is None:
            # The register response never arrived. Find the org the handler may
            # still have committed, or establish that there is none.
            org_id, asked = _reconcile_unanswered(api, hosted_env, t)
            t["org_id"] = org_id
            if org_id is None:
                if not asked:
                    # There MAY be an org we cannot name or delete. Declaring it
                    # is the only honest option — continuing silently would hide
                    # it, and this branch is reachable on an acknowledged-leak
                    # run (no signer) where the declaration IS the evidence
                    # (#14858 review 9).
                    _live(f"teardown: LEAKING an UNRESOLVED org for "
                          f"{t.get('email')!r} — its register response never "
                          f"arrived and this target offers no owner credential, "
                          f"so it can be neither listed nor deleted (#14858)")
                else:
                    # ⛔ "ASKED AND NOT FOUND" IS NOT PROOF OF ABSENCE on this
                    # lane. The listing is built from ACTIVE memberships, and
                    # `register_user` writes Team → Membership → APIKey → graph
                    # — so a register that the middleware kept running but whose
                    # worker died BEFORE the membership write is invisible here
                    # while its Team row (and possibly its graph) exist
                    # (#14858 review 11). Say so instead of reporting clean.
                    _live(f"teardown: could not CONFIRM ABSENCE of an org for "
                          f"{t.get('email')!r} — its register response never "
                          f"arrived and the listing (active memberships only) "
                          f"does not name it. If the handler committed before "
                          f"writing the membership, that org survives "
                          f"(#14858)")
                continue

        # ⛔ THE DELETE NEEDS THE SIGNER, AND ONLY THE SIGNER. This is
        # deliberately NOT `_can_tear_down`, which also honours
        # `E2E_REMOTE_LEAK_ACK=1`: that flag grants the right to CREATE WITHOUT
        # being able to delete (an operator's explicit acknowledgement), so
        # testing it here would send an ACK=1 run into the mint below with
        # `jwks is None` → AttributeError → `pytest.fail` on every module, which
        # is the `red + leaking` outcome the flag exists to avoid, and would
        # make this LEAK branch unreachable in every real run (#14858 review 7).
        # Two predicates, one question each: may I create? may I destroy?
        if hosted_env.get("jwks") is None:
            # Reachable only under E2E_REMOTE_LEAK_ACK=1 (the fixture refuses to
            # create otherwise) — so this is a DECLARED leak, logged loudly and
            # counted, not a silent one. It is not a failure: the run's opt-in
            # said to accept it, and reddening every module would add noise to a
            # leak the operator already acknowledged.
            _live(f"teardown: LEAKING org {org_id} — no owner credential for "
                  f"this target, so the delete door cannot be authenticated. "
                  f"This run was permitted only by E2E_REMOTE_LEAK_ACK=1; the "
                  f"harness cannot sign the session whose JWT the door "
                  f"requires (#14858)")
            continue
        try:
            # `_JWKSKeys.mint(url, user_id, email=…)` returns the TOKEN string —
            # the `(uid, token)` pair belongs to the `session_jwt` fixture, not
            # to this method.
            # A/ registered org is owned by the deterministic anchor; an
            # org minted through `/internal/provision` is owned by the `sub`
            # that created it — the delete must authenticate as THAT principal.
            uid = t.get("owner_user_id") or register_identity(t["email"])
            tok = hosted_env["jwks"].mint(
                hosted_env["supabase_url"], uid, email=t.get("email"))
            h = {"Authorization": f"Bearer {tok}"}
            # ⛔ `fetch(method="DELETE")`, not `.delete(…)`: `delete` is one of the
            # names `tools/sdk_privatise.py` sweeps, so every `receiver.delete(…)`
            # whose receiver the counter cannot prove is an SDK handle is charged
            # to the whole-tree residue RATCHET — and this receiver is a Playwright
            # `APIRequestContext`, where `fetch(method=…)` is the SAME call the
            # `.delete` helper wraps. Same request, one less false positive.
            r = api.fetch(f"/v1/organizations/{org_id}", method="DELETE", headers=h)
            if r.status not in (200, 202):
                failures.append(
                    f"{org_id}: DELETE /v1/organizations/{org_id} -> "
                    f"{r.status} {r.text()[:300]}")
                continue
            # POST-CONDITION — the delete must have LANDED, not merely been
            # accepted. A deleted org's export answers 410 (test_06 precedent);
            # 403 also means "not resolvable" on the owner path.
            r2 = api.get(f"/v1/organizations/{org_id}/export", headers=h)
            # ⛔ NOT 404. `410` is the product's answer for a deleted org and
            # `403` is what the owner path returns once the cascade removed our
            # membership (we proved ownership on the DELETE a moment ago, so a
            # 403 afterwards can only be the cascade's doing). A `404` is
            # ambiguous in the one direction that matters: a renamed/unmounted
            # export route ALSO returns it, and accepting it would make the
            # post-condition verify nothing — a false PASS on the only evidence
            # this teardown produces. Fail closed instead: the message names the
            # ambiguity so a route rename is diagnosed, not absorbed.
            if r2.status not in (410, 403):
                failures.append(
                    f"{org_id}: delete accepted ({r.status}) but the export "
                    f"answers {r2.status} — either the org is still live, or "
                    f"the export route moved (a 404 here is ambiguous and is "
                    f"NOT accepted as proof); the delete cannot be verified")
                continue
            # POSITIVE EVIDENCE, so a run's log can be read for "the teardown
            # actually ran" rather than only for the absence of a failure. The
            # wording is the honest one: the org is DELETED (scheduled, not
            # live); its graphs are deprovisioned by the product's cascade.
            _live(f"teardown: org {org_id} delete scheduled ({r.status}); "
                  f"export -> {r2.status} — org not live; its graphs are the "
                  f"cascade's (grace=0 in this harness)")
        except Exception as exc:
            failures.append(f"{org_id}: teardown raised {exc!r}")

    if failures:
        pytest.fail(
            "hosted-e2e org teardown failed (#14858) — the suite created orgs "
            "it did not delete; a failed teardown must not pass silently:\n  "
            + "\n  ".join(failures))


@pytest.fixture(autouse=True)
def _server_alive(hosted_env, request):
    """Crash detection: fail fast with the server log tail if the subprocess
    died mid-suite (instead of ~N raw connection-refused errors)."""
    server = hosted_env.get("server")
    if server is not None and server.proc.poll() is not None:
        pytest.fail(f"hosted server died before {request.node.name}:\n"
                    f"{server.stderr_tail()}")
    yield


# ── Billing helpers (hermetic tier bumps — zero Stripe network) ──────────────

def sign_stripe_event(event: dict, secret: str = WEBHOOK_SECRET) -> tuple[bytes, str]:
    """(raw_body, Stripe-Signature header) — HMAC over the RAW bytes
    (billing.verify_webhook_signature contract, test_billing._sign precedent)."""
    body = json.dumps(event).encode()
    ts = int(time.time())
    sig = hmac_mod.new(secret.encode(), f"{ts}.".encode() + body,
                       hashlib.sha256).hexdigest()
    return body, f"t={ts},v1={sig}"


def bump_team_tier(api, org_id: str, tier: str, *,
                   customer: str | None = None) -> str:
    """Drive the real webhook path to a tier bump (E2E-3-D semantics):
    checkout.session.completed binds team↔customer via client_reference_id
    (no `subscription` field → zero Stripe API calls), then
    customer.subscription.updated resolves the price via the LOCAL catalog.
    Returns the stripe customer id used."""
    cust = customer or f"cus_e2e_{uuid.uuid4().hex[:10]}"
    price_key = {"monthly": PRICE_IDS[tier]["monthly"]}
    checkout = {
        "id": f"evt_e2e_co_{uuid.uuid4().hex[:8]}",
        "type": "checkout.session.completed",
        "data": {"object": {
            "client_reference_id": org_id,
            "customer": cust,
            "customer_details": {"email": f"e2e-{org_id[:8]}@e2e.premise-labs.dev"},
        }},
    }
    body, sig = sign_stripe_event(checkout)
    r = api.post("/webhooks/stripe", data=body,
                 headers={"Stripe-Signature": sig})
    assert r.status == 200, f"checkout webhook: {r.status} {r.text()}"

    sub_updated = {
        "id": f"evt_e2e_su_{uuid.uuid4().hex[:8]}",
        "type": "customer.subscription.updated",
        "data": {"object": {
            "customer": cust,
            "status": "active",
            "items": [{"price": {"id": price_key["monthly"]}}],
        }},
    }
    body, sig = sign_stripe_event(sub_updated)
    r = api.post("/webhooks/stripe", data=body,
                 headers={"Stripe-Signature": sig})
    assert r.status == 200, f"subscription webhook: {r.status} {r.text()}"
    return cust
