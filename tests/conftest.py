"""D11 #578 — shared fixtures for the epic E2E suite.

provision_test_user: creates a provisioned test user (team + membership +
key) with tier + demo_seed control. Tier injection writes the Team node
directly (no user-facing tier path in v1). Used by E2E-1/3/4/5/10/11/12/13.
"""
from __future__ import annotations

import http.client
import ipaddress
import logging
import os
import shutil
import socket
import tempfile
import urllib.error
import urllib.request
from contextlib import suppress
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")


def _declare_offline_embedder_default():
    """#4387: declare the suite's offline embedder posture.

    huggingface_hub latches HF_HUB_OFFLINE at import; without the pair a
    blocked model load retries against the egress guard (1+2+4+8+8s) and can
    blow a request's 10s wait budget (measured: 504 instead of 200).
    ``setdefault`` keeps an explicit caller choice (e.g. HF_HUB_OFFLINE=0);
    live/integration items re-enable the network in
    ``_hermetic_egress_live_bypass``.
    """
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")


_declare_offline_embedder_default()

# RateLimitMiddleware (100 req/min per path+IP bucket) trips 429 in
# full-suite runs (>100 points per shared IP bucket — the same documented
# pattern as tests/test_hosted_api.py:22). Set BEFORE hosted_api imports so
# the middleware is constructed disabled; per-endpoint limiter tests
# (signup 2/24h, session 5/hr, recovery) delenv RATE_LIMIT_DISABLED — those
# read env at CALL time and stay live.
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")
# #2850: the loop-stall watchdog exits the process (os._exit) when the event
# loop stops ticking — that is the point in production, and catastrophic in a
# test runner that DELIBERATELY stalls the loop (the /healthz staleness tests)
# or that simply holds a GIL-heavy test for longer than the threshold. Tests
# exercise the watchdog with an injected exit_fn; the real one stays disarmed
# for the whole session.
os.environ.setdefault("TORTOISE_LOOP_STALL_EXIT_S", "0")
# The HARD ceiling (#10585) is the deliberate exception to that gate — it exits
# EVEN with a request in flight — so an ambient value is more dangerous here,
# not less: ``fly.toml`` and ``.env.example`` both document 600, and a developer
# who exported either would make any hosted-API test that arms the watchdog
# ``os._exit`` the runner. ASSIGNED, not ``setdefault`` (#10585 review P3):
# ``setdefault`` writes only when the key is ABSENT, which is the one case that
# is NOT the hazard — so it pins nothing in the case it exists for. Same shape
# and same reason as the ``TORTOISE_EMBEDDER_WARMUP`` pin below (#7015). A test
# that arms the ceiling deliberately still wins: ``monkeypatch.setenv`` applies
# after this and restores this value when the test ends.
os.environ["TORTOISE_LOOP_STALL_HARD_EXIT_S"] = "0"
# #2850: the dedicated liveness listener defaults to the fixed 0.0.0.0:9090
# deployment contract. An ephemeral port for the test session keeps parallel
# test sessions on one host from fighting over it (and never exposes a
# listener on a shared CI box); the 9090 contract is asserted directly.
os.environ.setdefault("TORTOISE_HEALTHZ_PORT", "0")
# #1686: TEST_MODE must be visible BEFORE tests._embedded imports tortoise.
# projection (tests/_embedded.py:27 imports it) — the module-body
# Thread.start stamp install is gated on TEST_MODE, and conftest's own
# `from tests._embedded import shared_proj` (below) is what triggers that
# import. (Call-time redirect checks are unaffected — only the module-body
# install gate needs the env early.)
os.environ.setdefault("TORTOISE_TEST_MODE", "1")

# #1789: the S4 delta contract is DEFAULT-ON in production (unset → delta).
# The pre-existing S4 assertions pin the LEGACY complete-list contract
# (content pins, byte-identity/revert pins, truncation fixtures), so the
# suite defaults to LEGACY here and delta-path tests opt in with
# ``monkeypatch.setenv("TORTOISE_S4_DELTA", "1")``. ``setdefault`` (not an
# ASSIGN) keeps a caller's explicit choice (e.g. a delta-default E2E run)
# authoritative; tests that need the UNset state must
# ``monkeypatch.delenv("TORTOISE_S4_DELTA", raising=False)`` because this
# module-level pin would otherwise shadow them.
os.environ.setdefault("TORTOISE_S4_DELTA", "0")

# #7015: the embedder autouse opt-out below is a *test* fixture, so it is too
# late for COLLECTION — and collection is where the race bites. Three shard
# files (test_3815_mitigation_moves_weight, test_ep_directional,
# test_issue94_annotate_ep_batch) build an SDK and call `_get_proj()` at MODULE
# level as a live-DB availability probe, so importing the module starts the
# #2952 background embedder warm-up (`EmbeddingModel.start_warm_up`) before any
# fixture runs. That thread's cold `import sentence_transformers` -> `torch`
# then overlaps a cold `sklearn`/`scipy` import in another collected module, and
# scipy's array-API dispatch raises `AttributeError: partially initialized
# module 'torch' has no attribute 'Tensor'` (mechanism in
# ``tortoise/heavy_imports.py``). On 1bb0b1a6c that ONE collection error failed
# shard (d)'s manifest step closed and reddened the required `python-ci-gate`.
# The opt-out must be in force BEFORE any test module is imported, so it is set
# here at conftest import. ASSIGNED, not `setdefault`: a pre-set value (a dev
# shell, a wrapper) must not be able to re-open the window, exactly as the
# per-test fixture does not honour one. Tests that need the warm-up ON
# delenv/patch it (`test_2952_degraded_read`).
os.environ["TORTOISE_EMBEDDER_WARMUP"] = "0"

# #6960: the budget for the cold embedder load that the opt-out above makes
# SYNCHRONOUS lives at the end of this import preamble — see the note beside
# `from tests._embedded import shared_proj`. It must NOT be set here: importing
# `tortoise.embeddings` runs `tortoise/__init__`, which reaches the embedded
# reaper, and the reaper resolves its lock path from the temp dir AT IMPORT. Set
# here it would run BEFORE `install_session_tmpdir()`, freezing `_LOCK_PATH` on
# the machine-shared dir (#3752/#1658) and reddening test_reaper's scoping guard.

# #1642 FIX 6: the session-end sweep loops discover->reap until the backlog
# is cleared or this wall-clock budget is exhausted, at a raised batch size
# — one completing suite can clear a multi-hundred orphan backlog (the old
# single batch_size=50 pass could not).
SWEEP_TIME_BUDGET = 30.0
SWEEP_BATCH_SIZE = 200

# #4740: the session-end sweep report's field set is owned by the report
# builder in `tortoise/embedded_reaper.py` (`_HYGIENE_REPORT_FIELDS`), which
# this conftest imports. The orphan-bound harness reads the contract and the
# builder from that module; there is no second declaration here to drift.

# #1371: opt-in fast interpreter-exit close for ephemeral embedded test
# servers (tortoise/embedded_lifecycle.py) — kills the ~10-15 min atexit
# teardown tail on every test run (local + CI + post-merge-validation, which
# all load this conftest). User-path DBs and explicit close() are unaffected.
os.environ.setdefault("TORTOISE_FAST_ATEXIT", "1")

# #1012: session-shared embedded projection fixture (construction centralized
# in tests/_embedded.py — one redislite server per session, not per test).
# tests/ is a namespace package (no __init__.py): resolve it via the repo
# root so conftest loads under `uv run pytest tests/` too (python -m pytest
# adds cwd, but uv run does not — CI uv-lock-check, issue #1012).
import sys  # noqa: E402, I001
from pathlib import Path  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# ── #3752: private per-session temp root (FIRST, before anything can write) ─
# The suite used to scratch directly in the SHARED system temp dir (35k
# entries; ~2k of them test-owned) and socket/pid discovery then scanned that
# whole tree — 2 minutes at 53% CPU, and a lookup that could match another
# test's or another session's socket. `install_session_tmpdir()` creates one
# private root (a `tt_` dir under a SHORT temp base, so ordinary scratch paths
# stay under the AF_UNIX sun_path cap and the reaper's `tt_`/ephemeral
# classification still applies), redirects `tempfile.tempdir` + `$TMPDIR` into
# it, and registers an atexit teardown that removes it wholesale — the leak
# class is fixed structurally, not per test file.
#
# Placement is load-bearing, exactly like TORTOISE_TEST_SESSION above: this
# must run at CONFTEST IMPORT and BEFORE the `tortoise.embedded_reaper` import
# below (transitively via `tests._embedded`), because that module resolves
# `ACTIVE_SUITES_DIR` and `_LOCK_PATH` from the temp dir ONCE, at import time.
# `TORTOISE_HOST_TMPDIR` (exported by the same call) keeps the marker dir
# host-global so a production/cron sweep still sees a live suite (#3752),
# while `_LOCK_PATH` stays in the sweep domain (the private root).
# The scan guard is installed unconditionally: any test that discovers files by
# walking the shared temp dir fails loudly, naming itself.
# #8746: the graph-delete refusal/failure record. Imported under a private alias
# so the call site in `_redislite_hygiene` reads as the sibling of
# `write_tolerated_cleanup_report` while staying off the module's public names.
from tests._live_utils import graph_delete_events as _graph_delete_events  # noqa: E402
from tests._tmpdir_hygiene import (  # noqa: E402
    install_scan_guard,
    install_session_tmpdir,
    install_tolerant_tempdir_cleanup,
    run_roots,
    sweep_stale_session_roots,
    write_tolerated_cleanup_report,
)

install_session_tmpdir()


def _tiktoken_session_cache_dir():
    """Resolve the tiktoken cache dir as `tiktoken.load` does (presence, then
    temp dir; an empty value disables caching) so the seed lands where the
    loader actually looks, including an operator-set cache override."""
    if "TIKTOKEN_CACHE_DIR" in os.environ:
        return os.environ["TIKTOKEN_CACHE_DIR"]
    if "DATA_GYM_CACHE_DIR" in os.environ:
        return os.environ["DATA_GYM_CACHE_DIR"]
    return str(Path(tempfile.gettempdir()) / "data-gym-cache")


# #4387: the tempdir redirect above makes tiktoken's cache cold every session,
# so a cl100k_base load would fetch over `requests`, which the egress guard
# blocks. Seed the vendored blob so deterministic tests stay offline.
_TIKTOKEN_SEED_DIR = Path(__file__).resolve().parent / "fixtures" / "tiktoken"
try:
    _tiktoken_cache = _tiktoken_session_cache_dir()
    if _tiktoken_cache:
        _TIKTOKEN_SESSION_CACHE = Path(_tiktoken_cache)
        _TIKTOKEN_SESSION_CACHE.mkdir(parents=True, exist_ok=True)
        for _seed in _TIKTOKEN_SEED_DIR.iterdir():
            _dst = _TIKTOKEN_SESSION_CACHE / _seed.name
            if _seed.is_file() and not _dst.exists():
                shutil.copyfile(_seed, _dst)
except OSError:
    pass
# AFTER the redirect, deliberately: this scans HOST_TMPDIR (the module constant,
# captured before the redirect) and its pid+start probe lazily imports
# tortoise.embedded_reaper — which must happen only once the private root is
# the temp dir, or _LOCK_PATH freezes on the shared temp dir for the whole
# session.
sweep_stale_session_roots()  # reclaim a SIGKILLed prior run's root, if any
install_scan_guard()
# #7735: `TemporaryDirectory.__exit__` cleans up with `ignore_errors=False`, so a
# directory a live embedded server still holds raises ENOTEMPTY out of teardown
# and reddens a shard whose tests all passed. Same invariant as this module's own
# teardown ("teardown must not convert a green suite red"), so it is fixed once
# here for every ``TemporaryDirectory(`` call site — counted by
# `git grep -o "TemporaryDirectory(" -- tests/ | wc -l` (OCCURRENCES, not
# lines: one line can hold two calls). No literal count is quoted on purpose:
# that command counts this comment too, so a number here re-stales on the very
# edit that adds it (#7735 review, F3a) — rather than per test file. It tolerates ONLY
# ENOTEMPTY and records the directory it leaves behind — deliberately not
# `ignore_cleanup_errors=True`, which would swallow every rmtree failure. The
# record is flushed to `tempdir-hygiene-end.json` at session end, because a
# passing test's log record is discarded by capture (#7735 review, F1).
install_tolerant_tempdir_cleanup()

# #6960: budget the cold embedder load this lane pays SYNCHRONOUSLY.
#
# The opt-out above (#7015) removes the warm-up that would have ABSORBED that
# load, so the first `create_point` (`encode_for_store` -> `EmbeddingModel.get`)
# pays it in-line. The product default is a REQUEST-path trade (300.0 since
# #13674, derived from the measured 156.5 s cold import; 90.0 when this was
# written). A pytest process is the OPPOSITE
# trade — it has a 15m shard watchdog and ~5m of real work — so abandoning a load
# that would have finished is strictly worse than waiting for it.
#
# Measured 2026-10-08 (this box, loadavg 172 on 10 CPUs): a cold load is 50.5s
# against that 90s budget, a 1.8x margin, while CI cold-loads one model in THREE
# shards at once on a 4-vCPU runner. On run 37723572956 the timeout fired
# repeatedly — a 90s block plus the 60s negative-cache gap is a 150s cycle and
# 900/150 = 6 — so six abandoned loads consumed the whole watchdog and killed
# test (c), test (f) and test (g) mid-line on the SAME test, reddening the
# required `python-ci-gate` on main and with it every PR's entry gate.
#
# 270.0, not 300.0 and not 240.0. The shard ALSO runs pytest's per-test
# `--timeout=300` (python-ci.yml), and the point is for THIS budget to fire FIRST,
# so the load is reported as a load rather than abandoned by the test harness at
# the same instant — 300 == 300 was the original defect. Within that ceiling the
# budget goes as high as the headroom allows, because the failure it prevents is
# ABANDONMENT: the worst cold load this incident OBSERVED was 204.64s (the
# previously-hanging test passed at 133.55s and 204.64s once the budget covered
# it), so 240 left only 1.17x over what we have actually seen.
#
# ⛔ RELATIVE TO THE PRODUCT DEFAULT THIS IS NOW THE LOWER NUMBER (`#13674` raised
# it 90.0 -> 300.0, which is the shard's own --timeout and therefore not a value
# this lane could adopt). That is DELIBERATE and safe in this direction: the lane
# firing first is exactly what it exists for, and a load that reaches 270 s in a
# test is reported as a load at 270 s instead of letting pytest kill the item.
# `tests/test_read_status.py::test_the_test_lane_never_out_budgets_the_hosted_
# prewarm` pins that the lane never out-budgets the hosted pre-warm; being BELOW
# the product default cannot violate it.

# #10010: the HuggingFace cache must NOT follow a redirected `$HOME`.
#
# `huggingface_hub` resolves its model cache from `$HF_HOME` (default
# `~/.cache/huggingface`, docs: "All environment variables are read at import
# time of huggingface_hub. Any modification made afterwards will not be taken
# into account."), and `sentence_transformers` is imported LAZILY — inside the
# first test that needs an embedding. A module whose fixture isolates `$HOME`
# (`tests/test_capture_session.py::_isolated_home`, added for #3662) therefore
# freezes the cache inside a PER-TEST tmp dir, so every such test process
# resolves an EMPTY model cache instead of the one CI provisioned.
#
# Measured on test-slow (e), PR #10010 head 2feca037f (run 41183376264, job
# 124496278891, self-hosted `pi-runner-x64-2`): every capture test paid a cold
# model load — the leg ran 120 of its 857 items in 2405 s and was killed by its
# 40 m watchdog with `rc=124` and ZERO failures, i.e. a red check no
# failure-identity could explain. The same mechanism is the one
# `test_carve_out_lane_provisions_the_embedder_offline` (#4387) already pins for
# another lane: an uncached load RETRIES/instantiates instead of using the
# provisioned copy, once per attempt, and the shard dies at its budget.
#
# Measured here (one file, standalone): 4 m 04 s with the leaked cache vs
# 1 m 42 s once the load resolves the provisioned model — the difference is two
# cold loads (77 s + 71 s) that find nothing under the redirected `$HOME`.
#
# ASSIGNED at conftest import, before any test module can import
# `huggingface_hub` (the same "in force BEFORE collection" rule the
# `TORTOISE_EMBEDDER_WARMUP` pin above follows): an env var set later is IGNORED
# by the already-frozen constants. `setdefault`, unlike the warm-up pin, so an
# operator's explicit `HF_HOME` (a shared cache, a hosted image) still wins.
# This fixes WHERE the cache is looked up — never WHETHER the embedder is
# required: a cold cache still degrades exactly as before, and the CI steps that
# provision it (`Cache HF embedding model` + `Embedding model REQUIRED`) keep
# owning availability.
def _default_hf_home(environ=None) -> str:
    """The cache root `huggingface_hub` itself would resolve — re-derived, not assumed.

    ⛔ The default is NOT unconditionally ``~/.cache/huggingface``: the vendor's
    own `environment_variables` reference says it *"Defaults to
    \"~/.cache/huggingface\" unless XDG_CACHE_HOME is set"*, and the constant is
    built that way (``huggingface_hub/constants.py``, v1.27.0)::

        default_home = os.path.join(os.path.expanduser("~"), ".cache")
        HF_HOME = os.path.expandvars(os.path.expanduser(os.getenv("HF_HOME",
            os.path.join(os.getenv("XDG_CACHE_HOME", default_home), "huggingface"))))

    This helper mirrors that expression exactly (including `XDG_CACHE_HOME`
    being honoured only when UNSET, i.e. `os.environ.get(key, default)` rather
    than an `or`, which differ for a set-but-empty value). Pinning the
    XDG-blind arm instead REDIRECTED the suite away from the cache the loader
    would have used on any host that sets `XDG_CACHE_HOME` — re-introducing the
    per-test cold load this pin exists to remove, on exactly those hosts, and
    silently, because the old pin could only compare the env value to itself
    (#10010 review F4). `tests/test_capture_session.py::
    test_the_default_hf_home_is_the_one_the_vendor_would_resolve` drives the
    real vendor constant in a subprocess and would fail on the old formula.

    `os.path.expanduser` NOT `Path.home()` for the same reason the vendor uses
    it: it reads the same mechanism (`~` expansion of the ambient HOME at THIS
    instant), so the two cannot disagree about which cache "default" means.
    """
    env = os.environ if environ is None else environ
    default_home = os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.expandvars(
        os.path.expanduser(
            os.path.join(env.get("XDG_CACHE_HOME", default_home), "huggingface")
        )
    )


os.environ.setdefault("HF_HOME", _default_hf_home())

from tortoise.embeddings import EmbeddingModel as _EmbeddingModelForTestLane  # noqa: E402

_EmbeddingModelForTestLane._LOAD_TIMEOUT_S = 270.0

from tests._embedded import shared_proj  # noqa: E402, F401, I001

# ── Epic #1647 (D-1=A): the test-session signal + redirect env ────────────
# Exported at CONFTEST IMPORT so the PRODUCT-side redirect
# (tortoise/projection/__init__.py) reads them without importing tests/
# (import cycle). TORTOISE_TEST_MODE is the test-session signal that gates
# the redirect (plan-review P0-4); TORTOISE_TEST_NO_REDIRECT is the in-repo
# carve-out exemption list (caller test-module stems, frame-identified);
# TORTOISE_TEST_SESSION is the session nonce folded into derived graph names.
from tests._embedded import TEST_NO_REDIRECT_STEMS  # noqa: E402

# (TORTOISE_TEST_MODE was already exported above — before the tests._embedded
# import — so projection's module-body Thread.start stamp install sees it;
# the call-time redirect checks read the env at construction regardless.)
from tortoise import projection as _projection_mod  # noqa: E402

_projection_mod._TEST_SESSION_ACTIVE = True
# #1686: install the Thread.start test-stem stamp AFTER the session flag is
# live (prod can never satisfy the flag, so even a leaked TEST_MODE=1 env
# cannot patch stdlib — see install_thread_stamp's docstring).
_projection_mod.install_thread_stamp()


# ── Epic #1686: per-thread test-module attribution ────────────────────────
# Record the RUNNING test module's stem on the current (main) thread so
# worker threads spawned during the test (TestClient portals, background
# threads) inherit it via projection's patched Thread.start — the
# frame-keyed carve-out exemption cannot see worker-thread stacks.


from tests import _live_gate  # noqa: E402


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """Record the running test module's stem on the current thread (#1686),
    then refuse a live-storage SKIP (#1436).

    tryfirst, and both jobs share this hook, because the ordering IS the fix:
    pytest resolves skip/skipif marks in the skipping plugin's tryfirst
    `pytest_runtest_setup`, before any fixture is set up — so a gate that lived
    in a session fixture (the shape `_p4_uri_required` uses) is never reached by
    a module whose tests are all mark-skipped. Measured on this box: an
    identical URI-less run reds 18 hermetic tests and reports "14 skipped",
    rc=0, for a live file. See tests/_live_gate.py.
    """
    try:
        stem = (item.module.__name__.rsplit(".", 1)[-1]
                if item.module is not None else None)
    except AttributeError:
        stem = None
    _projection_mod._record_current_test_stem(stem)
    _live_gate.refuse_live_skip(item)


@pytest.hookimpl(wrapper=True)
def pytest_collectreport(report):
    """Refuse a whole-module live-storage SKIP (#1436, #5084 remainder).

    A `pytest.skip(..., allow_module_level=True)` gate is decided during
    COLLECTION, one phase before the mark hook above: no item is created, so
    neither `pytest_runtest_setup` nor the `_p4_uri_required` session fixture
    ever runs, and pytest reports the module as a skip (rc=5 when it is the
    only selection, **rc=0 in a MIXED selection** — the shape a lane actually
    runs, and the shape pinned below). Without this, the in-process gate covers
    only the reason class, while CI's junitxml matcher enforces the reason AND
    collection classes — the CI/lane asymmetry `tests/_live_gate.py` exists to
    remove. (The matcher's third class, `is_embedder_reason_violation`, stays
    CI-only ON PURPOSE: a missing optional extra must remain a skip in a lane,
    and `tests/test_live_storage_fail_closed.py` pins those reasons as
    legitimate.)

    A WRAPPER, not `tryfirst`, because the outcome mutation has to happen
    BEFORE pytest's own accounting: `Session.pytest_collectreport` is itself a
    `tryfirst` impl and increments `testsfailed` on a report that is already
    failed, and only `testsfailed` decides the exit code. Mutating in a normal
    or tryfirst impl could register a red report that still exits 0 — the exact
    false GREEN this PR removes. `tests/test_live_storage_fail_closed.py` pins
    the rc with a child pytest run, so an ordering change fails there.
    """
    message = _live_gate.collection_violation(report)
    if message is not None:
        report.outcome = "failed"
        report.longrepr = message
    return (yield)


def pytest_runtest_teardown(item, nextitem):
    """Clear the main-thread stem at test end (#1686).

    Only the MAIN thread's slot is cleared — child threads keep their
    spawn-time inherited stems (bounded in practice: module-scoped portal
    threads spawn within one module; documented in projection)."""
    _projection_mod._record_current_test_stem(None)
os.environ.setdefault("TORTOISE_TEST_NO_REDIRECT", ",".join(TEST_NO_REDIRECT_STEMS))

# Cycle-5 P2-1 / cycle-6 P1-5: the session nonce is an OVERWRITE (never
# setdefault) — a pre-set env value (dev shell, CI wrapper, task runners)
# would freeze the nonce for every session, so concurrent sessions share one
# journal filename and session A's end-sweep drops session B's live graphs.
# 6 bytes = 12 hex = 48 bits (the width matches the derived-name hash
# guards). The overwrite is paired with a 12-hex shape guard: os.urandom(6)
# always yields 12 hex chars, so the assert can only fire on a broken
# platform — fail loudly rather than export a malformed nonce.
#
# #6323: the re-roll is scoped to a NEW PROCESS, so re-executing this body in
# the SAME process is idempotent. pytest loads this file as the top-level
# `conftest`, so `import tests.conftest` is a SECOND module whose body re-runs
# mid-session; an unconditional re-roll re-points the journal and makes the
# session read its OWN pre-import journal as a live peer, so
# `wipe_server(scope=None)` spares graphs the session minted. The owner-pid
# marker keeps the decision above intact in every other case: an externally
# pre-set value carries no marker and is still overwritten, and a forked child
# (marker pid != its own) still mints a fresh nonce exactly as before.
import re as _re  # noqa: I001, E402
_SESSION_OWNER_PID = str(os.getpid())
_prior_nonce = os.environ.get("TORTOISE_TEST_SESSION")
if (os.environ.get("TORTOISE_TEST_SESSION_OWNER_PID") == _SESSION_OWNER_PID
        and _prior_nonce
        and _re.fullmatch(r"[0-9a-f]{12}", _prior_nonce)):
    _SESSION_NONCE = _prior_nonce
else:
    _SESSION_NONCE = os.urandom(6).hex()
    assert _re.fullmatch(r"[0-9a-f]{12}", _SESSION_NONCE), \
        f"TORTOISE_TEST_SESSION must be 12 hex (48 bits), got {_SESSION_NONCE!r}"
    os.environ["TORTOISE_TEST_SESSION"] = _SESSION_NONCE
    os.environ["TORTOISE_TEST_SESSION_OWNER_PID"] = _SESSION_OWNER_PID


# ── #6136 (epic #5215 D3): xdist run identity for the active-suite markers ──
# pytest-xdist writes the SAME PYTEST_XDIST_TESTRUNUID into every worker of
# ONE `pytest -n` invocation (xdist/remote.py), so it names the RUN while the
# pid names the PROCESS. Both active-suite fixtures stamp it into their
# markers, letting a teardown distinguish a SIBLING WORKER (a different pid
# in THIS run — a concurrent process, but the same logical suite, with its
# OWN per-process journal) from a GENUINELY CONCURRENT SUITE (a different
# run, or a non-xdist process carrying no run id). Empty when xdist is not
# driving the session: a single process has no siblings, so nothing is ever
# reclassified as one. Without this split, `-n` made every worker but the
# last see a sibling as `others` and the per-session E2E-7 survivor
# assertion collapsed to once-per-job (defect 2 on #6136).
def _test_run_uid() -> str:
    """The identity shared by all workers of one `pytest -n` run ('' if none)."""
    return os.environ.get("PYTEST_XDIST_TESTRUNUID", "") or ""


def _is_sibling_marker(marker: dict, run_uid: str) -> bool:
    """True when `marker` belongs to another worker of THIS xdist run.

    Fail-closed: with no run id (`run_uid` empty — not under xdist, or a
    marker written before #6136) nothing is a sibling, so every foreign
    marker keeps its pre-#6136 deferral semantics.
    """
    return bool(run_uid) and marker.get("run") == run_uid


# ── Epic #1647 Task 2 Step 7: the session created-graph journal ───────────
# The journal path is resolved at CONFTEST IMPORT (cycle-4 P2-9) — product-
# side appends (the redirect + the frame-gated from_uri seam) fire during
# TEST-MODULE imports and collect-only runs, before any session fixture.
# The export is URI-GATED (divergence from the plan's unconditional export,
# documented in the epic changelog): on the embedded lane there is no server
# to sweep, and leaving the env unset keeps embedded runs from writing
# journal files that a later docker session's stale sweep would misread as
# dead sessions' drop sets (their graphs were never minted on the server).
from tortoise.config import is_db_uri as _is_db_uri_conftest  # noqa: E402
from tortoise.embedded_reaper import ACTIVE_SUITES_DIR as _ACTIVE_SUITES_DIR  # noqa: E402

# ── Hand the pytest-LOADED instance of this module to the tests that need its
# globals ─────────────────────────────────────────────────────────────────
#
# ⛔ DO NOT look it up as ``sys.modules["conftest"]``. That KEY is shared by
# EVERY ``__init__``-less conftest in the tree, and pytest lets a later one take
# it over. Measured 2026-10-06 at the #6269 head: once
# ``tests/e2e/auth/conftest.py`` has been collected — which the default
# ``uv run pytest tests/`` lane does, and every fast shard does NOT — the ONLY
# ``conftest.py`` module left in ``sys.modules`` is the nested one, and this
# module is in no entry at all (so a scan by ``__file__`` finds nothing either).
# Tests that then monkeypatch ``_ACTIVE_SUITES_DIR`` or drive
# ``_server_graph_hygiene`` reach a foreign module and die with
# ``AttributeError: <module 'conftest' from '.../tests/e2e/auth/conftest.py'>
# has no attribute '_ACTIVE_SUITES_DIR'`` — 10 failures, invisible to CI
# because no fast shard selects an ``e2e/`` file.
#
# ``__name__`` is the pytest-loaded name HERE; the ``tests.conftest``
# double-import carries ``__name__ == "tests.conftest"`` and is excluded by
# this guard (its body re-execution is its own documented hazard — see
# ``tests/_embedded.py``).
if __name__ == "conftest":
    import tests._embedded as _embedded_publish
    _embedded_publish.LOADED_CONFTEST = sys.modules[__name__]

# ── #4071: the embedded lane must not reach the CANONICAL store ───────────
# (ask #1 of #4028). A bare ``TortoiseSDK()`` resolves through
# ``tortoise/config.py::resolve_db_path()``, whose fallback is
# ``DEFAULT_DB_PATH = ~/.tortoise/tortoise.db`` — the OWNER'S REAL STORE. The
# URI-aware redirect in ``projection/__init__.py`` fires only for
# ``explicit_path and _uri and TORTOISE_TEST_MODE``, so in the sanctioned
# URI-less embedded lane nothing repointed it. Measured in #4071: a second
# copy of the real store taken ~30 min after the first held 6 ADDITIONAL
# ``guard-remove-test`` Points — a full local embedded run re-contaminates the
# store and undoes #4028's purge.
#
# Declared HERE, at conftest IMPORT time, and NOT in a session fixture. A
# fixture is structurally TOO LATE: test modules that construct a bare SDK in
# their MODULE BODY run during COLLECTION, before any session-scoped fixture
# (`tests/test_issue94_annotate_ep_batch.py`, `tests/test_topic_summarization.py`
# both do this and both recreated the canonical store under a fixture-based
# guard). This is the same "must be visible before module bodies run" reason
# the #1686 TEST_MODE note above gives.
#
# ``TORTOISE_DB_PATH`` is precedence 2 in ``resolve_db_path`` (ahead of the
# canonical default), so this ONE choke point covers every embedded
# constructor in the lane — including a test file that forgets an explicit
# path, which per-file edits cannot. It deliberately OVERRIDES any pre-set
# ``TORTOISE_DB_PATH``: an ambient value pointing at the real store is exactly
# the hazard.
#
# Gated on the SDK's OWN binding rule, not on ``is_db_uri``. ``sdk.py``
# branches on *any non-empty* ``TORTOISE_DB_URI``: a path-style URI binds
# ``_db_uri`` and never calls ``resolve_db_path``. Gating on ``is_db_uri``
# would therefore turn the guard ON for a path-style-URI session, and since
# ``resolve_db_path`` reads ``TORTOISE_DB_PATH`` at precedence 2 — ABOVE the
# path-style URI at precedence 3 — the guard would silently OVERRIDE that
# session's chosen target in every ``resolve_db_path()`` caller.
if not os.environ.get("TORTOISE_DB_URI"):
    from tests._embedded import register_session_tmpdir
    _EMBEDDED_LANE_GUARD_DIR = tempfile.mkdtemp(
        prefix="tortoise-embedded-lane-")
    os.environ["TORTOISE_DB_PATH"] = os.path.join(
        _EMBEDDED_LANE_GUARD_DIR, "tortoise.db")
    # #4096 hygiene: the guard tree must go through the session reclaimer, not
    # sit on disk for the life of the tmp root.
    register_session_tmpdir(_EMBEDDED_LANE_GUARD_DIR)
if _is_db_uri_conftest(os.environ.get("TORTOISE_DB_URI")):
    _JOURNAL_PATH = os.path.join(
        _ACTIVE_SUITES_DIR, f"{_SESSION_NONCE}.graphs.jsonl")
    os.environ["TORTOISE_TEST_JOURNAL_FILE"] = _JOURNAL_PATH
    import tests._embedded as _embedded_mod
    _embedded_mod._JOURNAL_FILE = _JOURNAL_PATH
    # The journal names graphs but not the SERVER they live on, and a stale
    # journal swept against the wrong instance dropped nothing yet counted
    # every entry satisfied — deleting the only ownership record those graphs
    # had (measured 2026-10-20: 0 of 2,331 graphs on the host's two instances
    # were named by any surviving journal). Bind it here, where the session's
    # target IS known, so `_stale_sweep` can refuse to consume a journal it is
    # not sweeping the right instance for. Best-effort (see the helper): an
    # unbound journal is swept the pre-fix way rather than never — so when the
    # bind fails for a session that DOES have a server target, the instance gate
    # silently does not apply to it and a wrong-instance sweep can consume the
    # journal. One line, next to the other `[server-graph-hygiene]` messages,
    # because nothing else reports it.
    if not _embedded_mod._bind_journal_instance(
            _JOURNAL_PATH, os.environ.get("TORTOISE_DB_URI")) \
            and _embedded_mod._uri_instance_key(
                os.environ.get("TORTOISE_DB_URI")):
        print("[server-graph-hygiene] this session's journal could NOT be "
              "bound to its instance — the stale sweep will treat it as "
              "UNBOUND (pre-fix behaviour: not instance-gated)")

# ── #7357: a test session must not be pointed at the CANONICAL store ──────
# Declared at conftest IMPORT time, for the same reason as the #4071 block
# above: test modules build an SDK in their MODULE BODY during COLLECTION
# (#7015's module-body probes), so a session-scoped fixture is structurally
# too late to stop the first mint. The measured harm this closes — a test
# suite that minted `test_mcp_*`/`test_registry_*` graphs ON the canonical
# instance, pushing its graph count over FalkorDB's `CACHE_SIZE` and aborting
# every fleet write with "graph was deleted or replaced while the query was
# running, aborting" — is recorded in `tests/_canonical_store_guard.py`.
#
# `pytest.fail` here is a COLLECTION error naming the guard; it is inert for
# the embedded/carve-out lane (no URI) and for every sanctioned test lane
# (different port).
# Imported HERE, not at the top: this module imports `tortoise`, and #1686
# requires `TORTOISE_TEST_MODE` to be in the environment before `tortoise` is
# first imported (the setdefault above).
from tests import _canonical_store_guard  # noqa: E402

_canonical_refusal = _canonical_store_guard.canonical_store_refusal(
    os.environ.get("TORTOISE_DB_URI"))
if _canonical_refusal:
    pytest.fail(_canonical_refusal)

def _session_will_connect(uri: str) -> bool:
    """Will this session actually connect to ``uri``? The SINGLE gate (#6073).

    Mirrors `_assert_backend_identity`'s own predicate: a loopback target, or a
    non-loopback one under the explicit `TORTOISE_TEST_ALLOW_REMOTE=1`
    override. It lives here, not in `tests/_embedded.py`, so the probe and the
    session can never disagree about whether a target is in play — and because
    that module is inside the #4097 env-read scan surface, where a new raw
    read would require a recorded ledger decision.
    """
    from tortoise.config import is_loopback_uri

    return is_loopback_uri(uri) or os.environ.get("TORTOISE_TEST_ALLOW_REMOTE") == "1"


# ── Epic #1647 Task 10 Step 1a (P4, plan-review P1-9): URI-required ───────
# Default pytest requires TORTOISE_DB_URI; the carve-out is the sole embedded
# surface. Declared FIRST among the session fixtures so the enforcement
# fails the run before any hygiene/sweep machinery spins up. The named
# helper lives in tests/_embedded.py (pinned by test_markers.py — the
# tests.conftest import would re-execute conftest's top-level code).
from tests._embedded import (  # noqa: E402
    EMBEDDED_FLOOR_FIXTURE_SOURCE,
    _assert_configured_db_answers,
    _assert_p4_uri_required,
    raise_embedded_start_timeout_floor,
    serialize_embedded_construction,
)
from tortoise.pricing import tier_limits  # noqa: E402  (late import: after TEST_MODE env wiring)
from tortoise.sdk import TortoiseSDK  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _p4_uri_required():
    """Epic #1647 P4: fail the session when TORTOISE_DB_URI is unset UNLESS
    TORTOISE_TEST_CARVE_OUT=1 is set (the carve-out job / tier-2 URI-less
    legs / e2e surfaces opt in). A URI-less run that is not the carve-out is
    the pre-epic shape — migrated files would construct embedded and
    green-pass on the wrong backend.

    #6073: then prove the configured DB actually ANSWERS. The URI gate above
    is a configuration check; against a wedged runtime it passes while every
    test below dies on its own socket timeout, which reads like a diff
    regression. Run second so the unambiguous URI-less failure wins.
    """
    _assert_p4_uri_required()
    _assert_configured_db_answers(
        will_connect=_session_will_connect(os.environ.get("TORTOISE_DB_URI", "")))


# ── #4883: per-test isolation for the process-shared routing env vars ──────
# pytest runs one process, so a test that writes one of these keys with a plain
# `os.environ[...] = ...` (no monkeypatch, no restore) leaks it into everything after
# it. `tests/test_uri_env_mutations_declared.py` (#2084) already guards this CLASS, but
# for `TORTOISE_DB_URI` only, so the leak survived for every other routing key.
#
# SCOPE — this closes the leak class. It is NOT the fix for the
# `test_pack_state.py::TestBackfillScript::test_apply_writes_to_introspection_read_target`
# flake that #4883 was opened for. That flake's root cause is redislite replaying a
# `.settings` registry whose recorded socket is gone — a recycled live pid satisfies
# every check in `_is_redis_running()`, which never validates the socket — so the client
# is handed a dead path and dies with `ConnectionError: Error 2 connecting to
# ...redis.socket. No such file or directory`. Tracked as #4879, fix in #4892. The victim
# passes `db_path` explicitly, so per-test env restoration cannot influence it. Do not
# read this fixture as evidence that flake is fixed.
#
# Function-scoped autouse, and ORDER-INSENSITIVE by construction: this fixture snapshots
# the pre-test values and `monkeypatch` restores the SAME pre-test values, so the end
# state is identical whichever teardown runs first. (pytest orders same-scope autouse
# fixtures by NAME, not declaration order — see the redislite-lane note further down — so
# nothing here may depend on setup order.) It is therefore a no-op for a correctly
# isolated test and repairs only a genuine un-restored write.
_ENV_ISOLATION_PREFIXES = ("TORTOISE_", "SUPABASE_", "PACK_STATE_")


def _isolated_env_keys():
    return [k for k in os.environ if k.startswith(_ENV_ISOLATION_PREFIXES)]


@pytest.fixture(autouse=True)
def _isolate_process_env():
    """#4883: restore TORTOISE_*/SUPABASE_*/PACK_STATE_* env after every test.

    A test may legitimately CHANGE these (via ``monkeypatch``, which undoes
    itself) — it may not legitimately LEAK them. Restoring the pre-test value
    per test makes each test hermetic for the keys the suite routes on, so
    order-dependent state cannot decide a result.
    """
    before = {k: os.environ[k] for k in _isolated_env_keys()}
    yield
    for k in _isolated_env_keys():
        if k not in before:
            os.environ.pop(k, None)
    for k, v in before.items():
        if os.environ.get(k) != v:
            os.environ[k] = v


# ⛔ NO process-global reset for `#10893`'s shared graph connection here.
#
# A per-test autouse `reset_shared_server_clients()` lived at this spot from
# review cycle 4 (`e2b43b0`-era, head `e2efb13c4353`) until it was removed here.
# THE RECORD OF WHY, because an earlier cut of this comment got it wrong:
#
#  * ⛔ CI's `test (a)` and `test-carve-out` reds were **NOT** this fixture, and
#    an earlier revision of this comment claimed they were. Measured from the run
#    logs at the parent head `3875a1b8a3a8`: shard `a` failed exactly the three
#    tests that base `82abff163863` also fails (`test_curation_11469`'s census,
#    and two in `test_status_as_reported_single_declaration_10524` — `ONTOLOGY.md:1181`
#    and `audit.py:582` pointer drift), and `test-carve-out` failed
#    `test_12067_three_mechanisms::test_the_mechanism_never_reaches_the_cypher_rel_position`
#    (`TypeError: …_spy_write() got an unexpected keyword argument 'raw'`), which
#    also reproduced at base `82abff163863` (its `_spy_write` took no `**kwargs`).
#    ⛔ It is NOT red on the head this branch now stands on: `main` has since given
#    that spy `**kwargs`, so `pytest tests/test_12067_three_mechanisms.py` is 67
#    passed here (measured). Base-owned, all.
#  * The LOCAL observation that motivated the removal, stated as what it is: two
#    full shard-`a` runs WITH the fixture each failed ONE extra test, a DIFFERENT
#    one each time (`test_6110_key_identity`'s key-index seek; then
#    `test_w4_why_enrichment`'s bounded batch read), while the same pool without
#    the fixture failed exactly the three base-owned ones. ⚠️ UNATTRIBUTED: a
#    later attempt to reproduce it by re-injecting the identical fixture produced
#    only the three, so this is an intermittent local observation, not a law —
#    and neither of those two files references the cache seam at all.
#  * What IS reproducible is the MECHANISM the fixture risks: a client the cache
#    published can be held by a handle outside the test that reset it, and
#    closing it under that handle surfaces as
#    `RuntimeError: Connection closed` on the next query (measured). A teardown
#    that runs after EVERY test is the wrong place to own that.
#
# ⛔ AND THE PROTECTION THE FIXTURE GAVE WAS REAL, so it is now LOAD-BEARING in
# the two places it is needed and must stay there: a test that counts
# `guarded_client`/`ConnectionPool` constructions is VACUOUS if an earlier test
# published a client for the same endpoint (`built == 0`, and the count assertion
# passes over nothing — the same shape `tests/test_bounded_raw_clients_3065.py`
# documents for `session_indexer`). `tests/test_10893_shared_graph_connection.py`
# resets in its own autouse fixture, and
# `tests/test_13722_projection_open_round_trips.py` resets before measuring a
# stamped pool. ANY NEW test of that kind must reset first.


@pytest.fixture(autouse=True)
def _isolate_last_used_gate():
    """⛔ THE #10893 COALESCING WINDOW MUST NOT CROSS TESTS.

    ``auth.last_used_due`` is process-global by design (one throttle per
    credential per process), so without this a test that authenticates a
    credential leaves it "already bumped" for the next test — which then
    observes NO ``api_keys.last_used_at`` write and reads as the #685
    write-through being broken. That is order-dependent state deciding a
    result, the same class ``_isolate_process_env`` and
    ``_isolate_record_health_registry`` exist for.
    """
    from tortoise.auth import reset_last_used_gate

    _drain_detached_telemetry()
    reset_last_used_gate()
    yield
    _drain_detached_telemetry()
    reset_last_used_gate()


def _drain_detached_telemetry():
    """Settle/cancel the telemetry tasks a test scheduled and did not wait for.

    ⛔ THE OTHER PROCESS-GLOBALS #10893 INTRODUCES (the detached-task set, and
    via ``reset_last_used_gate`` also the env-warning latch). ``hosted_api._DETACHED_TELEMETRY``
    holds tasks whose lambda resolves ``get_control_plane()`` at EXECUTION time,
    so a task still pending when a test ends would call the NEXT test's
    monkeypatched control plane with the PREVIOUS test's key id — order-dependent
    state deciding a result, and a later write-through assertion could pass for
    the wrong reason. A cancelled bump may or may not land (cancellation cancels
    the await, never a started worker), so the ``reset_last_used_gate()`` that
    follows this drain — not the cancel — is what makes the next test start
    clean; a task from a closed loop is skipped rather than raised over.
    """
    try:
        from tortoise import hosted_api as _ha
    except Exception:
        return
    for task in list(_ha._DETACHED_TELEMETRY):
        _ha._DETACHED_TELEMETRY.discard(task)
        loop = task.get_loop()
        if loop.is_closed():
            # Its loop is gone: nothing can wait for it, and cancelling from
            # here would raise into the fixture. Skipped, not raised over.
            continue
        if loop.is_running():
            # ⛔ ANOTHER THREAD'S LOOP IS NOT SAFE TO TOUCH DIRECTLY — a
            # TestClient/portal app runs its loop in its own thread while this
            # fixture body runs on the test thread; hop onto it instead.
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
            continue
        with suppress(Exception):
            task.cancel()


@pytest.fixture(autouse=True)
def _isolate_record_health_registry():
    """⛔ PROCESS-MEMORY HEALTH STATE MUST NOT CROSS TESTS (#14624 review F2).

    ⛔ THIS *IS* #14610's `_no_ambient_uncut_graphs`, under a different name.
    #14610 calls the same fixture `_no_ambient_uncut_graphs`; a grep for that
    name in this tree returns nothing, which reads as "the isolation is missing"
    when it is present and autouse. Do not add a second one: two autouse fixtures
    resetting one registry is one reset too many to reason about, and the census
    that compares the two branches by GREPPED NAME is what produced the false
    absence. The reset itself now also clears the per-graph warning throttle,
    because #14610 review cycle 3 fixed `reset_uncut_graphs` to clear it and this
    fixture deliberately does not reach into the module's private maps.

    `tortoise.record_writer`'s two `/health` populations (`_UNCUT_GRAPHS`,
    `_UNCUT_HALTED`) and their overflow counters are MODULE GLOBALS fed from the
    WRITE PATH, so a live leg that writes a real point on a graph with no cursor
    row legitimately leaves an entry for the rest of the process. The next
    module's health rows then read `record.ok: false` over a registry they never
    touched.

    MEASURED: `tests/test_14002_record_only_journal.py` followed by
    `tests/test_9548_record_arming_health.py` in ONE invocation reds SIX of that
    module's rows — including `test_a_usable_value_is_still_accepted` — while
    either file alone is green. The red names the wrong file, which is the
    order-dependent class `_isolate_process_env` above exists for, one layer
    down: env was not the leak, the module global was. Reset BEFORE each test so
    the registry is clean at the start of every assertion, and a test that wants
    entries seeds them itself.
    """
    try:
        from tortoise import record_writer
    except Exception:  # a missing optional import must not red a suite
        yield
        return
    reset = getattr(record_writer, "reset_uncut_graphs", None)
    if reset is not None:
        reset()
    yield


@pytest.fixture(scope="session", autouse=True)
def _no_ambient_dotenv():
    """#12407: a developer's repo-root `.env` is invisible to the suite.

    ``cp .env.example .env`` is the DOCUMENTED configure step, so a machine that
    followed the docs has one. After #12407 the two verbs that DISCLOSE it
    (``tortoise config show`` / ``doctor``) print an extra block or row *because
    it exists* — so those assertions would depend on the machine rather than the
    diff: green in CI (no `.env`), different locally.

    That is #4277's class one layer down. #4277 was ``.env`` defeating
    ``monkeypatch.delenv``; its fix was the loader's ``pytest`` guard, which
    covers the WRITING side. This covers the READING side: the daemon's `.env`
    path is pinned to one that cannot exist, so "there is no `.env`" is a
    property of the suite. A test that wants one writes it and patches this back
    (see ``tests/test_env_file_divergence.py``).

    Session-scoped and assignment-based (not ``monkeypatch``) so it is in force
    before every function-scoped fixture, including a module's own autouse ones;
    the originals are restored at teardown.

    ⛔ BOTH IN-PROCESS discovery surfaces are pinned, not just the daemon's.
    Pinning only ``dotenv_path`` leaves the CWD scan in
    ``_dotenv_unread_candidates`` finding the developer's real repo-root
    ``.env`` and reporting it as "read by NO entry point" — measured: with the
    daemon path pinned and a repo-root ``.env``, ``doctor`` still gained a
    machine-dependent row (fresh review of PR #12428, P2). A test that chdirs to
    ``tmp_path`` never sees this, which is why it has to be closed at the seam
    rather than per test.

    ⚠️ SCOPE — IN-PROCESS ONLY. A SUBPROCESS is born outside pytest, so the
    loader's `"pytest" not in sys.modules` guard does not apply there and it
    fills from the developer's real `.env`: measured, a `.env` with the
    documented `TORTOISE_DB_URI=docker://…` line makes
    `test_stdio_entrypoint_serves_full_registry` spawn a daemon that retries a
    dead port and exits 1 (413 passed, 1 failed) — with no `.env`, 467 passed.
    That is the LOADER's pre-existing behaviour, not this fixture's claim; closing
    it needs an env seam the loader honours (tracked on the loader side), and
    until then this docstring must not promise more than it pins.
    """
    from tortoise import __main__ as _cli
    from tortoise import dotenv_file

    original = dotenv_file.dotenv_path
    original_others = _cli._dotenv_unread_candidates

    def _absent() -> str:
        return os.path.join(tempfile.gettempdir(),
                            "tortoise-tests-no-dotenv", ".env")

    dotenv_file.dotenv_path = _absent
    _cli._dotenv_unread_candidates = lambda daemon_path: []
    try:
        yield
    finally:
        dotenv_file.dotenv_path = original
        _cli._dotenv_unread_candidates = original_others


@pytest.fixture(autouse=True)
def _no_ambient_record_arming(monkeypatch):
    """#9231 review P2: the record's arming keys are never ambient for a test.

    ``_isolate_process_env`` above RESTORES the ``TORTOISE_*`` keys after each
    test but does not CLEAR them, so a developer lane armed exactly the way
    ``.env.example`` documents (``TORTOISE_RECORD_DSN`` + the single-tenant
    ``_ORG_ID``/``_GRAPH_ID`` pair) armed every test that drives an
    ``EventAPI``/``TortoiseSDK`` door: the seam filed rows from pytest tmp-dir
    journals into that real record — rows no journal outlives — and the
    ``no_tenant`` legs in ``test_9078_*`` misdiagnosed the machine as a code
    defect. Clearing all FOUR per test makes the suite hermetic; a test that
    wants the record armed re-arms it with ``monkeypatch.setenv``, which is the
    only way an arming can reach a test now.

    The fourth key is ``TORTOISE_RECORD_SINGLE_TENANT`` (#9192): the pair is
    INERT without it, so clearing only the pair no longer makes the arming
    surface hermetic — a lane armed the way ``.env.example`` now documents
    would leave the DECLARATION ambient, and a test that sets the pair to prove
    the undeclared refusal would arm instead.

    The live door's breaker is PROCESS state by design (``record_writer.
    _breaker_open_until``), so it is reset on both sides too: a test that proves
    the bound must not leak a 60-second silence into the next one.
    """
    for name in ("TORTOISE_RECORD_DSN", "TORTOISE_RECORD_ORG_ID",
                 "TORTOISE_RECORD_GRAPH_ID", "TORTOISE_RECORD_SINGLE_TENANT"):
        monkeypatch.delenv(name, raising=False)
    # #10093: the per-graph ACL layer's DECLARED posture is the same hazard, and
    # a worse one. `TORTOISE_ACL_LAYER=off` is the HOSTED value shipped in
    # fly.toml, so it is the value a reader of fly.toml is most likely to export
    # locally — and it would turn every self-hosted ACL case into a vacuous
    # `absent_by_design` and red the docker lane's capability probe, for a reason
    # that has nothing to do with the test. Cleared per test; a test that wants a
    # posture sets it with `monkeypatch.setenv`, which is now the only way one
    # can reach a test. The once-per-process announcement latch is reset on both
    # sides for the same reason the record breaker is: a test that proves the
    # "said once" bound must not silence the next test's record.
    monkeypatch.delenv("TORTOISE_ACL_LAYER", raising=False)
    # `sys.modules.get`, never an import: this is an AUTouse fixture, so a direct
    # `from tortoise import hosted_api` would make the whole suite depend on that
    # module importing cleanly. Resetting a latch only matters when the module is
    # already loaded — which is exactly when a test can observe it.
    import sys
    _hosted = sys.modules.get("tortoise.hosted_api")
    if _hosted is not None:
        _hosted._ACL_ABSENCE_ANNOUNCED.clear()
    from tortoise import record_writer
    record_writer._close_live_breaker()
    yield
    if _hosted is not None:
        _hosted._ACL_ABSENCE_ANNOUNCED.clear()
    record_writer._close_live_breaker()


@pytest.fixture(autouse=True)
def _no_ambient_record_refusal():
    """#10648 review P2: the record's refusal STATE is process state, never ambient.

    `_record_health` folds ``monitoring.record_refusing()`` into `record.ok`, so
    ``health()``'s ``status`` reads ``degraded`` for ``RECORD_REFUSAL_WINDOW_
    SECONDS`` (300 s — longer than a whole shard) after ANY counted refusal in
    the same process. Two files that COUNT a refusal and four legs in
    ``tests/test_backup_watcher_health.py`` that assert ``status == "ok"`` through
    the REAL block are registered on the same ``api``/``core`` surfaces, so
    before this fixture existed those legs asserted "no earlier test tripped the
    seam" — an ordering dependency between test FILES, not a property of the
    watcher block.

    Three pieces of process state are cleared, and they are different facts:

    * the REFUSAL STAMP the window verdict is read from (#10185) — clearing a
      counter does NOT clear it;
    * the CUMULATIVE counter, through the module's own
      ``clear_record_write_failure_counters()`` — ONE call, because the family
      carries TWO labels now and ``Counter.remove`` takes the full set, so a
      per-reason ``remove(reason)`` raises ``ValueError`` (#14860);
    * …on BOTH sides, because a leg that stamps a refusal must not hand it to the
      next one either (the per-file copies this replaces cleared at setup only
      in ``test_9548``, which is exactly how the stamp outlived its file).

    Production never calls ``clear_record_last_refusal`` (test-only by contract):
    the stamp is what makes a refusal observable. Resolved through
    ``sys.modules``, so an un-imported monitoring module costs nothing — and if
    it is not imported, no refusal can exist.
    """
    _clear_record_refusal_state()
    yield
    _clear_record_refusal_state()


def _clear_record_refusal_state() -> None:
    """Clear the record seam's process-global refusal state (both facts)."""
    import sys

    monitoring = sys.modules.get("tortoise.monitoring")
    if monitoring is None:
        return
    monitoring.clear_record_last_refusal()
    # The snapshot is READ to enumerate the reasons, and one leg deliberately
    # patches it to raise (`test_a_failing_counter_snapshot_does_not_fail_open`).
    # Isolation hygiene must never be the thing that errors: this teardown runs
    # before a later-created `monkeypatch` is undone, and a raise here would
    # report that leg as an ERROR for a reason unrelated to what it asserts.
    # ⛔ ONE CALL, NOT A PER-REASON `remove()` LOOP (#14860): the family carries
    # TWO labels now, and `Counter.remove` takes the full label set — removing by
    # reason alone raises ``ValueError: Incorrect label count``, which this
    # teardown would have surfaced as an ERROR on a leg that had just passed.
    try:
        monitoring.clear_record_write_failure_counters()
    except Exception:  # a snapshot this test broke on purpose
        return


@pytest.fixture(autouse=True)
def _no_ambient_dead_heartbeat_ticker():
    """#12666: a CANCELLED heartbeat ticker is process state, never ambient.

    ``hosted_api._stop_liveness`` cancels the loop's heartbeat ticker; the
    cancelled task STAYS recorded in ``monitoring._HEARTBEAT_TASK``, and
    ``heartbeat_task_is_dead()`` answers True for it by design ("orderly
    shutdown; no further ticks are coming"), which disarms the ``/healthz``
    wedge term in ``monitoring.py`` for the REST OF THE PROCESS::

        wedged = bool(stale and demand and no_serve
                      and not heartbeat_task_is_dead())

    So any test that starts and stops a REAL hosted server (``test_dr_endpoints``,
    ``test_hosted_api``) hands every later wedge-reading test a 200 where it
    demands 503 — unless that later test resets the seam itself.

    MEASURED on this branch's rebased base ``origin/main`` ``d05688df59`` (this
    worktree, one pytest process each, ``TORTOISE_TEST_CARVE_OUT=1``):

    * ``tests/test_dr_endpoints.py`` + the two wedge nodeids of ``test_monitoring``
      — **124 passed with this fixture AND 124 passed with it neutered**. #12482
      gave ``TestHealthzListener`` its own class-local reset for this input, so
      the pairing that #12666 was filed for no longer reds at this base, and this
      fixture is NOT what greens it.
    * The LEAK is still there, and it is process-wide. Probing what each test
      OBSERVES at call time (a ``pytest_runtest_call`` hook reading
      ``monitoring.heartbeat_task_is_dead()`` and ``_HEARTBEAT_TASK``) across
      ``tests/test_dr_endpoints.py``: with this fixture neutered, **12 of that
      file's 122 tests** read ``True`` over a
      ``<Task cancelled …loop_heartbeat_task()>`` left by an earlier test; with
      the fixture in place, **0** do.
    * The red #12482 closed at class scope, as #12666 first reported it at
      ``30c9e7c4d3``: ``test_monitoring.py`` alone **219 passed**, and
      ``test_hosted_api.py`` + ``test_monitoring.py`` **2 failed, 722 passed,
      1 skipped** — both failures answering 200 with ``loop_stale: true``,
      ``served.registered: true``, ``status: "ok"``. The ``2 failed, 122
      passed`` shape this PR was opened against is a DIFFERENT composition
      (``test_dr_endpoints.py`` + the two wedge nodeids, measured at
      ``8dc4f06ba5``); it is the one the neutered run above turns into
      **124 passed**.

    ⛔ AT THIS BASE THE FIXTURE IS PREVENTIVE, NOT THE GREEN FOR A RED. No
    committed assertion reds when it is removed — the pair above is 124/124
    either way, because #12482 gave the one wedge-reading class its own reset.
    What it removes is the leaked state those 12 tests would otherwise inherit,
    and any future wedge-reading assertion that does not remember the seam. A
    committed falsifier would have to encode a cross-FILE collection order,
    which is the green-by-ordering-luck class this repo refuses, so the guard is
    pinned by the measurement above rather than by a test.

    ``_reset_heartbeat_task`` is the seam for exactly this — its own docstring
    says "Test seam: forget the recorded ticker (no cross-test latch to leak)".
    Production never calls it (0 call sites under ``tortoise/`` and ``tools/``;
    the record is CORRECT for a process that has stopped its ticker). The
    test-side callers all reach it from inside a scope that has to remember —
    ``test_monitoring.py``::``TestStallWatchdog._isolated_ticker`` and
    ::``TestHealthzListener._isolated_verdict_inputs`` (both CLASS-LOCAL autouse
    fixtures; the fixture is #12488's, its ticker reset landed with #12482)
    plus the hard-ceiling cases that reset inline, and
    ``test_12477_health_honesty.py`` — its ``_clean`` fixture (entry only) and its
    module-level ``_start`` helper, which forgets the closed loop's ticker so the
    tick arm stays testable.
    A fixture scoped to a class cannot cover a leg in ANOTHER file, and the two
    resets in ``test_12477`` both live INSIDE that file (one function-scoped
    fixture, one helper) and run on the way IN with nothing on the way out — so a
    leak still crosses FILE boundaries, and the next test to read the wedge term
    inherits a disarmed instrument unless it happens to remember the seam.
    Hence the conftest scope: the leak is process-wide, so the default has to be
    a clean process. Cleared on BOTH sides, so a leg that arms a ticker cannot
    hand it to the next one either.

    ⛔ THE PRODUCT KEEPS THE RECORD. Clearing a cancelled ticker inside
    ``_stop_liveness`` would make ``heartbeat_task_is_dead()`` answer False again
    and RE-ARM the hard stall ceiling (``LOOP_STALL_HARD_EXIT_S``), turning "the
    ticker is gone" back into "the loop is wedged" — the ``os._exit`` on a
    healthy process that guard exists to prevent (#2850). The stale record is
    correct for a process that has stopped its ticker; it is only wrong for a
    TEST process, which comes back to life without a fresh ``_start_liveness``.

    Resolved through ``sys.modules``, so an un-imported monitoring module costs
    nothing — and if it is not imported, no ticker can be recorded.
    """
    _forget_recorded_heartbeat_task()
    yield
    _forget_recorded_heartbeat_task()


def _forget_recorded_heartbeat_task() -> None:
    """Clear the recorded heartbeat ticker, if the module is even imported."""
    import sys

    monitoring = sys.modules.get("tortoise.monitoring")
    if monitoring is None:
        return
    monitoring._reset_heartbeat_task()


@pytest.fixture(autouse=True)
def _fresh_commit_ingest_budget():
    """#4051: start every test with an empty per-org commit ingest window.

    The window is PROCESS state keyed by ``org_id`` (``quota._commit_ingest
    _budget``), and most of the suite authenticates as the same ``team-001``
    org — so without a reset an earlier test's charges would spend a later
    test's minute and the 429 would land on the wrong test. Same rationale as
    ``_reset_ask_budget_for_tests`` for the ask lane's bucket.

    It RESETS the window and does not change the allowance: a test that wants a
    small window monkeypatches
    ``quota.MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG`` itself, and the rate-bound
    tests in ``test_commit_endpoint.py`` do.
    """
    from tortoise.quota import _reset_commit_ingest_budget_for_tests
    _reset_commit_ingest_budget_for_tests()
    yield
    _reset_commit_ingest_budget_for_tests()


@pytest.fixture(autouse=True)
def _fresh_default_row_mint_window():
    """#10025: start every test with an empty per-org default-row mint window.

    ``supabase_control._DEFAULT_ROW_MINT_RETRY`` is PROCESS state keyed by
    ``org_id`` (a 300 s window, so the API-key auth path does not re-attempt
    and re-log a mint that is PERMANENT for that org on every request). That is
    correct in production — one process, many orgs — and a hidden coupling
    between TESTS otherwise: the suite authenticates as a handful of shared
    orgs, so one test's un-healable mint suppresses the next test's attempt.

    Measured, not hypothetical (``CI`` ``flip-gate``, run 40315422548):
    ``tests/test_supabase_control.py::TestResolveApiKey::
    test_session_key_resolves_via_api_keys`` pins the MISS path's exact read
    count, and ``tests/test_auth_flip.py`` resolves a ``team-free-001`` key
    whose org has no ``graph_name`` (so its mint is a deliberate no-op that
    marks the window). ``.github/scripts/verify-cutover`` runs those two files
    in ONE pytest invocation, auth-flip first, so the pin read 3 instead of 6
    and the whole pre-deploy gate failed — a suite that passes file-by-file and
    reds the gate.

    Same rationale as ``_fresh_commit_ingest_budget`` above: reset the window,
    do not change the window. A test that proves the suppression itself calls
    twice within its own body, where the reset has already happened.
    """
    from tortoise.supabase_control import _DEFAULT_ROW_MINT_RETRY
    _DEFAULT_ROW_MINT_RETRY.clear()
    yield
    _DEFAULT_ROW_MINT_RETRY.clear()


@pytest.fixture(autouse=True)
def _isolated_embed_seam(monkeypatch):
    """#14186: every test starts on the in-process embedder seam.

    The seam is PROCESS state (a resolved backing, its collector thread, an
    optional worker subprocess) plus ELEVEN env levers, so without a reset a test
    that installs a fake backing or points at a worker would leave the next test
    — and the whole read/write path it exercises — encoding somewhere else. Same
    rationale as ``_fresh_commit_ingest_budget`` above: reset the state, do not
    change the defaults.

    ⛔ It also CLEARS the levers, and that half is load-bearing: a leaked
    ``TORTOISE_EMBED_BACKING=worker`` makes every later test's ``compute_embeddings``
    skip the local-model availability check and try to spawn a process, which
    would present as a scatter of unrelated failures rather than one.

    ⛔ THE LIST IS NOT SPELLED HERE (review F8). It is
    :data:`tortoise.embed_seam.SEAM_ENV_LEVERS`, the module's own census, so a
    lever added there is cleared here automatically — the hand-written tuple this
    replaced had missed ``ENV_WORKER_STARTUP_S``, and a shell that exported it
    made ``test_a_real_worker_starts_answers_and_dies_with_its_stdin`` depend on
    the ambient environment. One row in the seam's suite pins that census against
    the module's ``ENV_*`` constants, so the tuple cannot drift either.
    """
    from tortoise import embed_seam

    for name in embed_seam.SEAM_ENV_LEVERS:
        monkeypatch.delenv(name, raising=False)
    embed_seam.reset_seam()
    yield
    embed_seam.reset_seam()


@pytest.fixture(scope="session", autouse=True)
def _fresh_capture_spool():
    """#3963: start every pytest SESSION with a fresh capture spool.

    Under pytest, ``tortoise.capture_spool.spool_dir()`` redirects to
    ``<tmp>/tortoise-capture-spool-tests/<sha256(test-id)>`` — keyed by test id
    so a test AND any process it spawns share one spool (the fail-closed guard
    that stops a test touching the developer's real captures). The key is
    stable across RUNS, so a second run of the same test would inherit run 1's
    `filed_key` and silently skip the capture — the suite would stop being
    re-runnable. Wipe the tree once per session.
    """
    import shutil
    from pathlib import Path

    shutil.rmtree(Path(tempfile.gettempdir()) / "tortoise-capture-spool-tests",
                  ignore_errors=True)
    yield


@pytest.fixture(autouse=True)
def _capture_consent_default_on(monkeypatch):
    """#4276: make the capture consent opt-in INHERITED, not repeated per test.

    #3615 made hosted capture explicit and opt-in (``TORTOISE_CAPTURE``,
    **product default OFF**) — that decision is untouched. This is a
    TEST-SUITE default only: a real user's environment never sets the
    variable, so ``capture_consent_enabled()`` still declines for them.

    Without it, every test that drives a transmitting path (``session
    capture`` / ``sessions import`` / ``session drain``) must opt in itself,
    and each new such test written against the pre-#3615 "the credential
    implies consent" model re-breaks the suite (#4276, first row:
    ``tests/test_session_verify.py``).

    The NEGATIVE tests declare their exception EXPLICITLY with
    ``monkeypatch.delenv`` — the decline/parity matrix in
    ``test_capture_consent.py``, ``test_session_capture_e2e.py`` and
    ``test_cli_global_config.py`` — so a gate that fails OPEN on the unset
    variable still turns them RED. That discrimination is mutation-verified
    in #4276 (fail-open gate ⇒ 13 decline tests red).

    Function-scoped and ``monkeypatch``-based, so the grant cannot leak past
    the test that used it.
    """
    from tortoise.capture_consent import CAPTURE_OPT_IN_ENV

    monkeypatch.setenv(CAPTURE_OPT_IN_ENV, "1")
    yield


@pytest.fixture(autouse=True)
def _mcp_capture_consent_default_on():
    """#8547: mirror the suite-wide consent grant for the SERVER-side MCP door.

    The MCP capture tool now requires the client-carried consent assertion
    (``X-Tortoise-Capture``), bound per request by the HTTP middleware. Tests
    that call the tool function directly have no HTTP request, so the suite
    default binds the consented answer; the decline tests in
    ``tests/test_capture_consent.py`` opt back out explicitly (the fixture is a
    dependency there, so ordering is deterministic). The PRODUCT default stays
    fail-closed (an unbound request context is DECLINED).
    """
    from tortoise.capture_consent import use_request_capture_consent

    with use_request_capture_consent(True):
        yield


@pytest.fixture(autouse=True)
def _no_ambient_dispatch_escalate(monkeypatch):
    """`#15629`: the escalate rung is PRODUCT-default-ON and TEST-default-OFF.

    The owner's `#14924` option-B decision arms `TORTOISE_S3_DISPATCH_ESCALATE`
    when it is unset, and that is what ships. This fixture is a SUITE default,
    not a product one: a real user's environment never sets the variable, so a
    real capture still runs the rung.

    ⛔ WHY IT EXISTS. `extractor_v2` now constructs the rung on the capture path
    by DEFAULT, so every test that drives `extract_session_v2` over a batch with
    two comparable points would — on a box that exports a provider key — issue
    one PAID model call per ambiguous pair and let a remote model decide a verdict
    the test asserts (`held` vs `escalated`). That is a non-hermetic suite: green
    in CI (no keys ⇒ the rung fails closed) and different on a developer's box.
    Same class as `no_provider_keys` (#3695/#5477), and it is the reason this
    fixture pins the EXPLICIT `"0"` rather than deleting the variable — deleting
    it is now the ARMED state.

    A test that wants the armed path declares it: `monkeypatch.delenv(...)` (the
    product default) or `setenv(..., "1")`. Function-scoped and
    `monkeypatch`-based, so the disarm cannot leak past the test that used it.
    """
    monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "0")
    yield


@pytest.fixture(scope="session", autouse=True)
def _serialize_embedded_construction():
    """#3546: install ONE process-wide embedded construction lock, once.

    The #3505 double-start race is a PROCESS-wide invariant (see
    `tests/_embedded.EMBEDDED_CONSTRUCTION_LOCK` for the mechanism and its
    scope), so it can never be closed by per-file lock objects: the two copies
    #3511 installed each serialized only their own module, leaving every other
    embedded fixture exposed. `tests/test_invites_http.py` was one — its
    seeded Membership landed on the loser daemon, so the app's registry anchor
    read an empty graph and POST /v1/invites 403'd
    ("Requires owner or admin role in team") instead of reaching its 402/200
    branch, reddening 20 of its tests.

    Session-scoped and autouse so it is in place before the first test
    constructs anything, and so it covers files that do not exist yet. Declared
    immediately AFTER `_p4_uri_required` so that gate stays the first session
    fixture to run (same-scope autouse fixtures are set up in declaration
    order); this fixture never needs a URI itself.
    """
    mp = pytest.MonkeyPatch()
    serialize_embedded_construction(mp)
    yield
    mp.undo()


@pytest.fixture(scope="session", autouse=True)
def _embedded_start_timeout_floor():
    """#10437: lift redislite's embedded start wait for this process, once.

    A shard runs 4 xdist workers beside other CI jobs, and every embedded start
    spends up to redislite's `start_timeout` (default 10 s) waiting for the
    daemonized `redis-server` to create its unix socket. On a loaded host that
    wait EXPIRES and the client raises `RedisLiteServerStartError("The
    redis-server process failed to start")` for a server that is merely slow —
    measured red on run 41253635128 leg `test-slow (a)`, in a file the PR under
    test did not touch, where it then blocked the merge through
    `ci-introduced-failure`.

    Session-scoped and autouse so it is in place before the first construction,
    and so it covers files that do not exist yet — the same reasoning (and the
    same 60 s value) as the three per-file call sites #1988 established. The
    mechanism and the measurements are in `tests/_embedded.py`.

    It names its own ``source`` so the floor is ATTRIBUTABLE to this fixture:
    those three per-file call sites set the same class attribute to the same 60
    and never restore it, so the live value cannot tell this fixture apart from
    a file that merely ran earlier in the same worker.
    """
    raise_embedded_start_timeout_floor(source=EMBEDDED_FLOOR_FIXTURE_SOURCE)
    yield


@pytest.fixture(scope="session", autouse=True)
def _reclaim_session_tmpdirs():
    """#4096: reclaim SESSION-scoped test temp trees at the very end of the run.

    `tests/conftest.py:shared_embedded_db` and `tests/_embedded.py:shared_proj`
    each `mkdtemp` one shared tree for the whole session and (before this) never
    removed it. They cannot reclaim locally: their consumers never close their
    servers, and the pass-2 sweeps in `_redislite_hygiene` / `_server_graph_hygiene`
    read the socket/pid markers *inside* those trees — removing the tree in the
    shared fixture's own teardown (which reverse setup order places BEFORE the
    sweeps) would destroy that evidence and could orphan a live redislite server
    (#4068/#1005).

    `autouse`, and with no dependency on the shared fixtures, so it is set up
    regardless of which tests request the shared trees; it reads the registry they
    populate (`tests._embedded.SESSION_TMPDIRS`). The teardown-last edge is
    **structural, not alphabetical**: `_redislite_hygiene` declares this fixture as
    a dependency, so setup runs reclaim -> redislite -> server_graph and
    reverse-order teardown runs server_graph -> redislite -> reclaim. (pytest orders
    same-scope autouse fixtures by NAME, not declaration order — a rename would
    silently invert a declaration-order assumption.)
    """
    yield
    from tests import _embedded as _embedded_mod
    _embedded_mod.drain_session_tmpdirs()


_CALIBRATION_POSTURE_ENV = "TORTOISE_EP_REQUIRE_CALIBRATION"


@pytest.fixture(autouse=True)
def _restore_ep_calibration_posture():
    """Isolate the process-global fail-closed calibration knob per test.

    Three suites disable it for their own synthetic fixtures with a bare
    ``os.environ.setdefault`` (``test_decide``, ``test_ingest_safety``,
    ``epic903_fixtures.fresh_sdk``), and that mutation is never undone — so a
    test running LATER in the same process silently inherits the DISABLED
    posture. ``test_calibration.py::test_require_calibration_default`` asserts
    the fail-closed DEFAULT, so it reds whenever it happens to run after one of
    them in the same shard (reproduced: ``pytest tests/test_decide.py
    tests/test_calibration.py::test_require_calibration_default``).

    Snapshot/restore the ONE knob around every test so each suite's posture
    stays its own. A conftest guard rather than call-site edits: the mutators
    are shared helpers (``epic903_fixtures.fresh_sdk``) and new callers would
    re-introduce the leak.
    """
    saved = os.environ.get(_CALIBRATION_POSTURE_ENV)
    yield
    if saved is None:
        os.environ.pop(_CALIBRATION_POSTURE_ENV, None)
    else:
        os.environ[_CALIBRATION_POSTURE_ENV] = saved


@pytest.fixture
def provision_test_user():
    created = []
    tmpdirs = []

    def factory(tier: str = "free", demo_seed: bool = True):
        tmpdir = tempfile.mkdtemp()
        tmpdirs.append(tmpdir)
        # Epic #1647 (plan-review P1-5): under a supported URI, sweep the
        # shared non-test "e2e-tests" namespace to a guard-passing per-test
        # test_e2e_<uuid> (the SDK maps it to test_e2e_<uuid>_tortoise,
        # sdk.py L1115-1123) — "e2e-tests" would mint the non-test
        # team_e2e-tests graph on the server, shared by the whole suite.
        # URI unset → today's namespace unchanged (P1 zero-change).
        # ⛔ MIRROR THE REDIRECT'S OWN PREDICATE, not a lookalike. The SDK's
        # redirect asks `projection._is_supported_uri_scheme` (scheme compared
        # LOWERCASED); `config.is_db_uri` compares the scheme verbatim, so an
        # upper-case `DOCKER://…` made `is_db_uri` False while the SDK still
        # redirected to the server — and this gate would then skip the teardown
        # entirely, leaking 2-3 graphs per `test_user` call with every test
        # green (#14858 review 10). Ask the same function the redirect asks; the
        # `is_db_uri` form stays as a harmless fallback for older trees.
        from tortoise.config import is_db_uri as _is_db_uri
        from tortoise.projection import (
            _is_supported_uri_scheme as _supported_uri,
        )
        # Recorded as a FACT, not re-derived at teardown: the decision that "a
        # temp dir reclaims nothing here" belongs to the setup that minted the
        # graphs, and re-reading the environment later is a second, independent
        # state read that can disagree with it.
        _db_uri = os.environ.get("TORTOISE_DB_URI")
        _uri_backed = bool(_db_uri) and (
            _supported_uri(_db_uri) or _is_db_uri(_db_uri))
        _ns = "e2e-tests"
        if _uri_backed:
            _ns = f"test_e2e_{os.urandom(4).hex()}"
        sdk = TortoiseSDK(os.path.join(tmpdir, "e2e.db"), namespace=_ns)
        # ⛔ RECORD BEFORE ANYTHING CAN RAISE — INCLUDING `_org_create` ITSELF.
        #
        # Under a supported URI the SDK's redirect sends this instance to the
        # SERVER, and `_org_create` materialises graphs *before* it returns: its
        # first two statements are `_get_proj()` / `_get_registry()`, each of
        # which creates a graph on the server (`test_e2e_<ns>_tortoise` and its
        # `_control_plane` twin), and its own rollback deletes only the `Team`
        # node (sdk.py:51711-51716). Measured (#14858 review 4): a raise inside
        # `_org_create` leaves BOTH graphs present with nothing naming them, and
        # a setup ERROR is exactly the state nobody inspects for leaks. The
        # provisional record carries the namespace, which is enough to find and
        # drop those graphs even though no org id was ever returned.
        # ⛔ THE ORG NAME IS GENERATED BEFORE `_org_create` SO IT CAN BE
        # RECORDED. #16812: `_org_create` materialises the org's DEFAULT graph
        # as the OPAQUE `org_{tid}` (never `org_<org_name>`). Capture the id
        # `_org_create` mints AT ITS SOURCE (the module's `ulid`) so the
        # provisional record names `org_{tid}` deterministically — never a
        # global control-plane diff, which cannot see a raise before the :Graph
        # row is written and could misattribute a concurrent peer's graph
        # (#14858 review 5 / #16812 review 2).
        from unittest.mock import patch as _mock_patch

        from tortoise.sdk import ulid as _real_ulid

        _org_name = f"e2e-{os.urandom(4).hex()}"
        record = {"sdk": sdk, "org_id": None, "namespace": _ns,
                  "graph_name": None, "uri_backed": _uri_backed}
        created.append(record)

        _minted_ids: list[str] = []

        def _record_ulid() -> str:
            val = _real_ulid()
            _minted_ids.append(val)
            return val

        with _mock_patch("tortoise.sdk.ulid", _record_ulid):
            try:
                team = sdk._org_create(_org_name)
            except BaseException:
                if _minted_ids:
                    record["graph_name"] = f"org_{_minted_ids[-1]}"
                raise
        # The org exists now, so the record can name it — the teardown can then
        # use the product's own cascade instead of only dropping graphs.
        record["org_id"] = team["id"]
        record["graph_name"] = team["graph_name"]
        lim = tier_limits(tier)
        # #310 (review fix 16b): mirror production CREATE semantics — write
        # max_points (= max_graph_nodes, GAP-B mapping). #4010: max_sessions is
        # written as NULL (unlimited) — it is never a cap, and a leftover
        # number here would re-create exactly the trap the issue names.
        sdk._get_registry().query(
            "MATCH (t:Team {id:$id}) SET t.tier=$tier, t.max_graphs=$mg, "
            "t.max_users=$mu, t.max_api_keys=$mk, t.max_points=$mp, "
            "t.max_sessions=$ms, t.ops_allowance=$ops, t.graph_size_cap=$nodes",
            params={"id": team["id"], "tier": tier,
                    "mg": lim["max_graphs_per_team"], "mu": lim["max_users_per_team"],
                    "mk": lim["max_api_keys"], "mp": lim["max_graph_nodes"],
                    "ms": None, "ops": lim["included_write_ops_per_month"],
                    "nodes": lim["max_graph_nodes"]},
        )
        if demo_seed:
            try:  # noqa: SIM105
                sdk._graph_create(team["id"], "demo", kind="custom")
            except Exception:
                pass
        user_id = f"user-{os.urandom(4).hex()}"
        sdk._membership_create(team["id"], user_id, "owner")
        return {"sdk": sdk, "org_id": team["id"], "api_key": team["api_key"],
                "graph_name": team["graph_name"], "org_name": team["name"],
                "user_id": user_id}

    yield factory
    # #14858: TEAR DOWN WHAT WAS MINTED, on the store that actually holds it.
    #
    # The `rmtree` below reclaims an EMBEDDED store — the graphs live in the
    # temp dir and vanish with it. It reclaims NOTHING on a RECORD/CLOUD-backed
    # session: under a supported TORTOISE_DB_URI the SDK's redirect
    # (projection/__init__.py: explicit_path AND _uri AND TORTOISE_TEST_MODE)
    # sends `TortoiseSDK(<tmpdir>)` to the SERVER, so one fixture call minted
    # three graphs on the instance (measured at the #14858 head:
    # `test_e2e_<hex>_tortoise`, its `_control_plane` twin, and
    # `org_<name>`) while the temp dir held none of them. That is the leak
    # `tools/reap_empty_test_graphs.py` measured at 148 empty graphs / 216 MB
    # (#13205) — the row was reclaimed, the graph was not.
    #
    # Strict on purpose: `teardown_org` re-reads presence after every drop and
    # raises, so a teardown that stops working fails the test that created the
    # org instead of passing with a leak (#14858 acceptance).
    #
    # ⛔ ONE ORG'S FAILURE MUST NOT SKIP THE OTHERS' TEARDOWN, AND MUST NOT SKIP
    # THE CLOSE/RECLAIM BELOW. A bare `teardown_org(...)` in this loop would
    # let the first raise abort the remaining orgs (leaking their graphs on the
    # shared store — the very defect, amplified) and leave every SDK and temp
    # dir open for the rest of the session. So: attempt EVERY teardown, always
    # close and reclaim, then re-raise so the test is still red.
    _teardown_errors: list[str] = []
    for rec in created:
        if not rec.get("uri_backed"):
            continue  # an embedded store died with its temp dir below
        try:
            # ⛔ ONE PLACE INTERPRETS A RECORD (`teardown_record`), so the loop
            # cannot drop the provisional `org_<name>` argument that the
            # setup-failure path needs — a mutant that removed it here used to
            # survive every behavioural test (#14858 review 12).
            from tests._org_teardown import teardown_record
            teardown_record(rec)
        except Exception as exc:
            _teardown_errors.append(f"org {rec.get('org_id')}: {exc}")
    for rec in created:
        try:  # noqa: SIM105
            rec["sdk"].close()
        except Exception:
            pass
    # #4096: close first (above), then reclaim — removing the tree under a live
    # redislite server would orphan it.
    for d in tmpdirs:
        shutil.rmtree(d, ignore_errors=True)
    if _teardown_errors:
        raise RuntimeError(
            "provision_test_user teardown left orgs behind on a RECORD/CLOUD-"
            "backed store (#14858) — the graphs leak on every run. Every org "
            "was attempted and every SDK/temp dir was reclaimed; the failures "
            "are:\n  " + "\n  ".join(_teardown_errors))


@pytest.fixture
def test_user(provision_test_user):
    return provision_test_user(tier="free", demo_seed=True)


@pytest.fixture
def sdk_factory(tmp_path):
    """Shared embedded-SDK factory for the #432 suite (Tasks 1/2/3/5).

    Each call builds a TortoiseSDK on a FRESH embedded redislite DB file under
    the per-test tmp_path (unique per call), so concurrent workers (threads)
    each get an isolated graph. Embedded-vs-docker concurrency note
    (plan-review P2): the embedded redislite server is shared per-path but is
    NOT multi-connection-safe — two TortoiseSDK instances on the SAME path in
    one process each open their own server and last-close wins on the DB file.
    Tests that need cross-SDK sharing on one graph must run against a live
    FalkorDB (TORTOISE_DB_URI=docker://...) instead; the seq-atomicity test
    (Task 3) follows the plan's per-worker fresh-SDK construction.

    ensure_schema=False (default): :GraphEvent schema is created lazily by
    append_event on first emit (Task 3). ensure_schema=True eagerly installs
    it (used by the duplicate-append test).
    """
    import os

    def factory(_tmp_path=None, *, ensure_schema=False, namespace=None):
        base = _tmp_path if _tmp_path is not None else tmp_path
        db_path = os.path.join(str(base), f"evt-{os.urandom(4).hex()}.db")
        # Epic #1647 (D-1=A): URI-aware seam — under a supported
        # TORTOISE_DB_URI the redirect flips the SDK's internal path=
        # construction to the server; pass a guard-passing per-call
        # namespace so the graph name is the deterministic
        # test_suite_<uuid>_tortoise (honored verbatim by the redirect)
        # instead of a path-derived name. URI unset → today's construction
        # (namespace None) unchanged.
        from tortoise.config import is_db_uri as _is_db_uri
        if namespace is None and _is_db_uri(os.environ.get("TORTOISE_DB_URI")):
            namespace = f"test_suite_{os.urandom(4).hex()}"
        sdk = TortoiseSDK(db_path, namespace=namespace)
        if ensure_schema:
            from tortoise import event_store
            event_store.ensure_event_schema(sdk._get_proj())
        return sdk

    return factory


@pytest.fixture(scope="session")
def shared_embedded_db():
    """One shared embedded FalkorDBLite DB for the whole session (#221 R5).

    R5 mitigation for the redislite process leak (#176): tests that need an
    embedded (redislite) DB create ONE server per session instead of one per
    test. Each test wipes the graph on its own (or the per-test graph name
    isolates it), so state never leaks across tests while the subprocess
    count stays at 1.

    Restored 2026-08-08 (#647): the D11 conftest rewrite (#578) dropped this
    fixture but seven test files (test_ep_selector, test_ranking,
    test_recall_gaps_subgraph, test_recall_state,
    test_sdk_legacy_coverage, test_search_sessions_temporal,
    test_session_semantic_search) still depend on it. Kept via #281: the
    branch's own copy survived its merge of main (main had dropped the
    fixture at that point; the #647 restoration landed on main afterward).

    # TODO(#176): stopgap — remove when the redislite root-cause fix lands.
    # Issue #1005: superseded by lifecycle finalize (tortoise.FalkorDB /
    # TortoiseSDK close on GC) + the _redislite_hygiene session sweeps below;
    # kept because the fixture's shared path is still the cheap way for the
    # seven dependent files to share one server.
    #
    # Epic #1647 (D-1=A): URI-aware seam — this fixture yields the
    # session-stable shared PATH; under a supported TORTOISE_DB_URI the
    # consumers' path= constructions redirect to the server (the redirect
    # derives a per-session test_shared_<hash12> graph from this same
    # session-stable path, preserving the shared-tier semantics: one shared
    # server graph per session, per-test wipes). URI unset → today's
    # embedded shared server, unchanged.
    """
    import tempfile as _tf

    from tests._embedded import register_session_tmpdir

    tmpdir = _tf.mkdtemp(prefix="tortoise_shared_embedded_")
    register_session_tmpdir(tmpdir)
    db_path = os.path.join(tmpdir, "shared.db")
    yield db_path


@pytest.fixture(scope="session", autouse=True)
def _redislite_hygiene(_reclaim_session_tmpdirs):
    """Bound redislite orphan accumulation (#1005) + index-pid files (#1231).

    Session start: register this suite in the active-suite registry and run
    a CONCURRENCY-SAFE sweep (dir-gone/stale records only — never a live
    server of a concurrently running suite, which may sit at 0 clients
    between tests). Session end: run a full sweep, but only when no other
    suite is still active — otherwise defer to the last suite standing.

    #1231: an atexit fallback runs the stale index-pid sweep (and removes
    this suite's marker) when the process exits abnormally (pytest killed,
    watchdog SIGINT) so test-spawned lock files never accumulate.
    """
    import atexit
    import time
    import uuid

    # #4740 review 11: the builder and the probe are reached through the
    # MODULE attribute rather than a bare imported name.
    from tortoise import embedded_reaper
    from tortoise.embedded_reaper import (
        ACTIVE_SUITES_DIR,
        _ReaperLock,
        _run_sweep,
        active_suite_markers,
        active_suite_tokens,
        sweep_stale_index_pid_files,
    )

    marker_dir = ACTIVE_SUITES_DIR
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    marker_path = None
    try:
        os.makedirs(marker_dir, exist_ok=True)
        marker_path = os.path.join(marker_dir, token)
        # #1642 FIX 5: record the suite process's START time alongside its
        # pid — a recycled pid (the number reused by a different live
        # process) then reads as a stale marker, so a SIGKILLed suite can
        # never defer later sweeps to only-safe forever (#1448).
        from tortoise.embedded_reaper import _process_start_time
        start = _process_start_time(os.getpid())
        with open(marker_path, "w") as fh:
            fh.write(f"pid={os.getpid()}\n")
            if start is not None:
                fh.write(f"start={start}\n")
            # #6136: run identity — a sibling xdist worker (different pid,
            # same run) must be distinguishable from a genuinely concurrent
            # suite at sweep time. Omitted (not written empty) when not under
            # xdist, so active_suite_markers() reads run=None exactly like a
            # pre-#6136 marker.
            run_uid = _test_run_uid()
            if run_uid:
                fh.write(f"run={run_uid}\n")
    except OSError:
        # never fail the suite over hygiene; remove any partial marker so a
        # poison file cannot degrade every future suite's sweep to only-safe
        # (the foreign-pytest guard still covers the markerless case)
        if marker_path:
            try:  # noqa: SIM105
                os.remove(marker_path)
            except OSError:
                pass
        marker_path = None

    # Epic #1647 Task 9 Step 3 (P3 hygiene gating): the sweeps become
    # no-ops on docker halves — gated on whether ANY embedded redislite
    # server is actually running (O(servers) pgrep, never the tempdir walk).
    # Docker halves create no embedded servers by construction (the 17
    # carve-out files moved to the URI-unset carve-out job; migrated files
    # redirect), so the gate logs "no hygiene action" (E2E-7) instead of
    # burning sweep time; a leftover embedded server (carve-out mis-wiring,
    # an embedded-lane straggler like tests/eval/retrieval/test_oracle)
    # still gets reaped — the gate is on ACTUAL creation, never a blind
    # lane assumption.
    def _embedded_servers_running() -> bool:
        from tortoise.embedded_reaper import _pgrep_redis_servers
        try:
            return bool(_pgrep_redis_servers())
        except Exception:
            return True  # probe failure: run the sweep (fail-safe direction)

    def _sweep(only_safe: bool) -> dict:
        if not _embedded_servers_running():
            return {"no_embedded_servers": True}
        try:
            lock = _ReaperLock()
            if not lock.acquire():
                return {"skipped": "reaper-lock-held"}
            try:
                # Full end-sweep: disable the boot cooldown — at session end
                # no new client can appear, so servers younger than the 30s
                # cooldown are still safe to reap (otherwise the last minute
                # of the suite's servers leak until the next suite; observed
                # as 13 orphans on CI, issue #1005 follow-up).
                prev = os.environ.get("TORTOISE_REAPER_MIN_UPTIME")
                if not only_safe:
                    os.environ["TORTOISE_REAPER_MIN_UPTIME"] = "0"
                try:
                    # #1642 FIX 6: loop discover->reap until the time budget
                    # is exhausted or the backlog is cleared, at a raised
                    # batch size — ONE completing suite must be able to clear
                    # a multi-hundred backlog (the old single batch_size=50
                    # pass could not; the 445-orphan wave needed 9 sweeps).
                    deadline = time.monotonic() + SWEEP_TIME_BUDGET
                    # The budget bounds ITERATIONS, not wall time — one
                    # iteration at batch 200 with kill_pacing 0.4 takes ~80s
                    # of pacing, so a multi-hundred backlog can run past the
                    # 30s soft budget (review P2; it still terminates). The
                    # cron sweeps every 20 min make up the difference.
                    # #4740 review 9: the raw composition — the pre-sweep
                    # probe (`before`), the sweep, the post-sweep probe
                    # (`left`) and their arrangement into the report — lives in
                    # `embedded_reaper.build_end_sweep_report` (behaviourally
                    # pinned in tests/test_reaper.py). Both probes run while
                    # TORTOISE_REAPER_MIN_UPTIME still holds this sweep's own
                    # setting (the `finally` below restores it); `None` (not 0)
                    # marks a failed probe. The module-attribute call and
                    # probe (see the import block above) are pinned by
                    # `test_conftest_sweep_returns_build_end_sweep_report`.
                    # `own_probe` (#1005) is the SAME-instant read restricted to
                    # this RUN's session roots, so the CI orphan gate can bind
                    # to a population this run owns instead of the host-wide
                    # count that also contains other jobs' and other workers'
                    # servers (the 9-vs-8 and 22-vs-14 false reds).
                    return embedded_reaper.build_end_sweep_report(
                        lambda: _run_sweep(
                            dry_run=False, batch_size=SWEEP_BATCH_SIZE,
                            only_safe=only_safe, jobs=8, kill_pacing=0.4,
                            # Epic #1647 (PR #1684 CI-fix): the suite is
                            # ENDING — a server that ignores SIGTERM for 3s
                            # gets SIGKILL regardless; the default 10s wait ×
                            # many servers compounds past pytest-timeout under
                            # CI load (observed: TestMcpHandlers teardown
                            # timed out at 600s with the reaper in _kill).
                            sigterm_timeout=3.0,
                            # deadline is threaded INTO reap(): the eager
                            # pre-probe cache is skipped and the record loop
                            # aborts once the budget is spent — the end-sweep
                            # can never run past pytest-timeout on a large
                            # stale backlog (observed: >300s teardown timeout
                            # redding the leg with the reaper in _kill/probe).
                            deadline=deadline),
                        deadline,
                        # #8599: the PID SET, not a count. The report's
                        # `before`/`left` are `len()` of these two readings and
                        # the vanished-before-discovery term is the difference
                        # between the pid sets and what discovery examined — a
                        # count alone cannot say which server left, so a server
                        # that shut down before discovery used to make the CI
                        # gate report "the sweep's own measurement is broken"
                        # on a green run. One reading per seam: deriving the
                        # counts from these same reads is what stops `before`
                        # describing a different instant than the sets it is
                        # reconciled against.
                        embedded_reaper.live_embedded_server_pids,
                        own_probe=lambda: (
                            embedded_reaper.own_live_server_count(
                                run_roots())),
                    )
                finally:
                    if prev is None:
                        os.environ.pop("TORTOISE_REAPER_MIN_UPTIME", None)
                    else:
                        os.environ["TORTOISE_REAPER_MIN_UPTIME"] = prev
            finally:
                lock.release()
        except Exception as exc:  # never fail the suite over hygiene
            return {"error": str(exc)}

    # Session start: only dir-gone/stale records are safe while other suites
    # may be mid-run (their per-test servers are 0-client between tests).
    start_result = _sweep(only_safe=True)
    print(f"[redislite-hygiene] start sweep: {start_result}")

    # #1231: atexit fallback — when this process exits abnormally (pytest
    # killed, watchdog SIGINT) the normal teardown below never runs; clean
    # the stale index-pid files and our own active-suite marker anyway so
    # test-spawned lock files don't accumulate on shared dev boxes.
    _teardown_ran = [False]

    def _atexit_cleanup() -> None:
        if _teardown_ran[0]:
            return
        if marker_path:
            try:  # noqa: SIM105
                os.remove(marker_path)
            except OSError:
                pass
        try:
            removed = sweep_stale_index_pid_files(dry_run=False)
            if removed:
                print(f"[redislite-hygiene] atexit stale index-pid cleanup: "
                      f"{len(removed)} removed")
        except Exception:
            pass

    atexit.register(_atexit_cleanup)

    yield

    # Session end: remove our marker first, then check for other active
    # suites (markers). #1642 FIX 4: foreign-suite detection is marker-FILE-
    # based ONLY — the pgrep -f "pytest" check was removed: it matched ANY
    # process with "pytest" in its cmdline (including the investigator's own
    # `pgrep -fl "pytest"` command and other agents' shell commands), a
    # permanent false positive that degraded every end-sweep to only_safe
    # forever. Markers verified by (pid, start_time) identity (FIX 5) are
    # the reliable signal; pre-#1005 conftest suites without markers are a
    # bounded residual — their servers converge via the scheduled reaper
    # (FIX 1) and the cron's orphan confirmation.
    # Full sweep only when we are the last suite standing.
    if marker_path:
        try:  # noqa: SIM105
            os.remove(marker_path)
        except OSError:
            pass
    others = [t for t in active_suite_tokens()
              if t != token and t.split('-', 1)[0] != str(os.getpid())]
    foreign_matches: list[dict] = []
    for m in active_suite_markers():
        # Epic #1647 (cycle-6 P2-16 / cycle-7 P1-2 — branch (a)): own/foreign
        # is PID-GROUPED, never token-compared. A docker session writes TWO
        # markers in ACTIVE_SUITES_DIR — its embedded-format marker
        # ({pid}-{uuid8}) AND the docker-format marker ({pid}-{nonce12}, the
        # Task 2 Step 7 session-end fixture) — same pid, different tokens. A
        # token-based predicate counts the session's OWN second marker as a
        # foreign suite: `others != []` forever → every end-sweep degrades to
        # only_safe and the 6 P2 carve-out stems' embedded servers leak (the
        # orphan-survival hazard). PID-grouped: a same-pid marker is OWN
        # regardless of token fragment — one session, one suite.
        if m.get("pid") != os.getpid():
            foreign_matches.append({"pid": m["pid"], "token": m["token"]})
    # #1642 FIX 4 review P2: keep the diagnostic signal real (was hardcoded
    # False after the pgrep-based foreign detection was removed).
    foreign = bool(foreign_matches)
    # #1005 (epic #1647 E2E-7): close this process's OWN live embedded clients
    # BEFORE the end-sweep probes the population. The sweep's `left` is a
    # pgrep taken during fixture teardown; while the suite's own clients are
    # still open, every server they hold reads as a live-client server and
    # reap() declines it (embedded_reaper.py's 0-client gate) — so `left`
    # measures the suite's own client count (147 in the post-#4927 CI
    # sample) while the workflow's post-exit probe measures the residue (5).
    # Comparing those two is not a same-seam comparison, so `COUNT <= left`
    # is structurally incapable of failing on the leak it exists to catch.
    # Closing through the SAME idempotent seams atexit uses
    # (close_embedded_clients — the #1371 fast-close, the guarded `_t_close`,
    # and the raw-client `_cleanup` fallback) disconnects the pools while the
    # process is alive, so the sweep probe now measures the population the
    # workflow probe will, and the bound becomes meaningful. This runs AFTER
    # the other session finalizers: `_redislite_hygiene` tears down last
    # (every fixture that depends on it, including `_server_graph_hygiene`,
    # has already been finalized), so no finalizer is left holding a client
    # it still needs. Best-effort: hygiene never fails the suite over this.
    try:
        from tortoise.embedded_lifecycle import close_embedded_clients
        _pre_closed = close_embedded_clients()
        if _pre_closed:
            print(
                "[redislite-hygiene] in-process close before end sweep: "
                f"{_pre_closed} client(s)")
    except Exception:
        pass  # a failed close must not fail the suite (the sweep still runs)
    end_result = _sweep(only_safe=bool(others))
    print(f"[redislite-hygiene] end sweep (other-suites={len(others)}): "
          f"{end_result}")
    # #1231: normal teardown completed — the atexit fallback must not re-run.
    _teardown_ran[0] = True
    # Issue #1103: pytest capture swallows the print above, so the sweep
    # decision is invisible in CI logs. Mirror it to a file the CI orphan
    # check can dump. Best-effort — never fail the suite over hygiene logging.
    try:
        import json as _json
        log_dir = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
        log_path = os.path.join(log_dir, "redislite-hygiene-end.json")
        with open(log_path, "w") as fh:
            _json.dump({
                "token": token,
                "other_suites": others,
                "foreign_pytest": foreign,
                "foreign_pids": foreign_matches,
                # #1005: the run's own session temp roots — the attribution key
                # the CI orphan gate uses to separate this run's servers from
                # every other process sharing the host's process table. Written
                # even when empty: a report that OMITS it is `unattributable`,
                # never silently 0.
                "own_roots": run_roots(),
                "sweep": end_result,
            }, fh, indent=2)
    except Exception:
        pass
    # #7735: same capture trap as #1103 above — a PASSING test's
    # `logger.warning` is discarded (verified: 0 occurrences under the CI
    # flags), so the tolerated ENOTEMPTY leaks are mirrored to their own
    # artifact, which the workflow dumps. Best-effort; writes nothing when no
    # leak was tolerated.
    #
    # #8746 review r2/r3 P3: `drop_test_graph`'s tolerated refusals/failures have
    # the SAME capture problem (a passing test's teardown warning is discarded),
    # so they ride THIS artifact as an extra section — the one file the
    # suite-session jobs already dump. Written HERE, not in
    # `_server_graph_hygiene`, because that fixture is URI-gated while
    # `live_proj` skips on a TCP probe and also runs URI-less: this finalizer is
    # the lane-INDEPENDENT one and tears down AFTER the server sweep (reverse
    # setup order), so it sees every event either way.
    write_tolerated_cleanup_report(
        extra={"drop_test_graph_events": _graph_delete_events()})


# ── Epic #1647 Task 2 Step 7 (P2-14/P0-3/P1-8/P1-9/P2-3/P2-4) ─────────────
# The docker-lane session journal + stale/session-end/atexit sweeps. Mirrors
# _redislite_hygiene's active-suite registry + defer-to-last-suite-standing,
# sharing the SAME marker directory + liveness helpers (active_suite_markers
# / _process_start_time) so the recycled-pid guard (#1642 FIX 5) applies to
# docker sessions too. Declared AFTER _redislite_hygiene so its teardown runs
# BEFORE the reaper's (pytest tears session fixtures down in reverse setup
# order) — the server sweep completes before the redislite end-sweep.
_SERVER_SWEEP_GRAPH_LIST_CONSTANT = 20  # E2E-7: absorbs pre-existing/foreign


@pytest.fixture(scope="session", autouse=True)
def _server_graph_hygiene(_redislite_hygiene):
    """Docker-lane session sweep (URI set only).

    Session start: write this session's docker-format active-suite marker
    ({pid}-{nonce}, same pid=/start= lines as the embedded format so
    active_suite_markers() parses it identically — cycle-4 P2-1/P1-6), then
    run the STALE sweep: drop DEAD sessions' journaled graphs (liveness via
    active_suite_markers — cycle-8 P2-7; bare marker-file existence is NOT
    the liveness rule). Session end: drop THIS session's own journaled
    graphs (file = single source of truth, cycle-8 P1-2) and defer the FULL
    leftover sweep (scope=None) to the last suite standing (PID-grouped,
    cycle-6 P2-16). Atexit: repeat the own-journal drop when the session
    dies abnormally so the next session's stale sweep finds the journal
    already drained.

    Failure policy (cycle-8 P2-3/P2-4): log-and-continue; the journal file is
    removed when no OWNED graph FAILED to drop (keep-on-partial — a failed
    drop keeps the journal so the next session's stale sweep retries it). A
    PRESERVED non-owned name does NOT keep the journal (#7795): retrying
    cannot make it ours, so the journal is consumed while those graphs
    remain. Skip-on-non-loopback (cycle-4 P1-8): ALLOW_REMOTE sessions end
    green.
    """
    from tortoise.config import is_db_uri as _is_db_uri_srv
    uri = os.environ.get("TORTOISE_DB_URI", "")
    if not uri or not _is_db_uri_srv(uri):
        yield
        return  # embedded lane — nothing to sweep
    import atexit
    import json as _json

    from tests._embedded import (
        _JOURNAL_FILE,
        _leftover_sweep,
        _live_graph_names,
        _owned_survivors,
        _read_journal,
        _session_end_own_sweep,
        _stale_sweep,
        _sweep_census,
        _sweep_proj,
        _uri_default_graph_name,
    )
    from tortoise.embedded_reaper import _process_start_time, active_suite_markers

    nonce = os.environ["TORTOISE_TEST_SESSION"]
    docker_token = f"{os.getpid()}-{nonce}"
    marker_path = None
    try:
        os.makedirs(_ACTIVE_SUITES_DIR, exist_ok=True)
        marker_path = os.path.join(_ACTIVE_SUITES_DIR, docker_token)
        start = _process_start_time(os.getpid())
        with open(marker_path, "w") as fh:
            fh.write(f"pid={os.getpid()}\n")
            if start is not None:
                fh.write(f"start={start}\n")
            # #6136: run identity — see the embedded-marker note above.
            run_uid = _test_run_uid()
            if run_uid:
                fh.write(f"run={run_uid}\n")
    except OSError:
        marker_path = None  # never fail the suite over marker hygiene

    # Session-start stale sweep — our own marker is live, so our own journal
    # (possibly holding module-import appends) is never classified dead.
    try:
        stale = _stale_sweep(uri, skip_on_non_loopback=True)
        # Census by OUTCOME, not by list length: a journal that was SKIPPED was
        # not dropped, and this counter is the signal a future reader uses to
        # judge whether the sweep is working (#5084's evidence was exactly this
        # number). See `_sweep_census` for why `len(stale['stale'])` is wrong.
        dropped, elsewhere = _sweep_census(stale.get("stale", []))
        if dropped:
            print(f"[server-graph-hygiene] stale sweep: "
                  f"{len(dropped)} dead session journal(s) dropped")
        # A journal bound to ANOTHER instance is deliberately NOT consumed (its
        # graphs are not on this server, so "absent here" proves nothing) —
        # report it, because the only session that can reap those graphs is one
        # pointed at that instance.
        if elsewhere:
            # Grouped by target: a host with N stranded lane journals printed N
            # ~70-char reasons at EVERY lane start, and every entry for the same
            # instance was repeated. Keyed on the reason's own "targets X" tail
            # so the grouping cannot drift from what the sweep recorded.
            by_target: dict[str, int] = {}
            for r in elsewhere:
                target = r["skipped_instance"].rsplit("this sweep targets ", 1)[-1]
                by_target[target] = by_target.get(target, 0) + 1
            shown = sorted(by_target.items())
            detail = ", ".join(f"{n} for {t}" for t, n in shown[:5])
            if len(shown) > 5:
                detail += f", +{len(shown) - 5} more target(s)"
            print(f"[server-graph-hygiene] {len(elsewhere)} dead journal(s) left "
                  f"for another instance ({detail})")
    except Exception as exc:
        print(f"[server-graph-hygiene] stale sweep skipped: {exc}")

    _teardown_ran = [False]

    def _atexit_cleanup() -> None:
        if _teardown_ran[0]:
            return
        try:  # noqa: SIM105
            _session_end_own_sweep(uri, _JOURNAL_FILE, skip_on_non_loopback=True)
        except Exception:
            pass  # hygiene never fails the interpreter exit
        if marker_path:
            try:  # noqa: SIM105
                os.remove(marker_path)
            except OSError:
                pass

    atexit.register(_atexit_cleanup)

    yield

    _teardown_ran[0] = True
    # Cycle-5 P2-3: capture the journal size BEFORE the sweep — the sweep
    # deletes the journal, so "journal size" is unreadable after.
    journal_size = len(_read_journal())
    journal_names = set(_read_journal())
    try:
        own = _session_end_own_sweep(uri, _JOURNAL_FILE, skip_on_non_loopback=True)
    except Exception as exc:
        own = {"error": str(exc)}
        print(f"[server-graph-hygiene] session-end sweep failed: {exc}")
    # Cycle-6 P2-16: deferral is PID-grouped — same-pid markers (our own
    # embedded + docker markers) never defer; only a DIFFERENT pid does.
    # #6136 (epic #5215, D3): under `-n` a different pid is NOT sufficient.
    # xdist workers are different pids belonging to ONE run, each owning its
    # OWN per-process journal (the session nonce is per-process), so a
    # sibling's graphs are never in OUR journal. Two predicates are kept
    # distinct because they guard actions with different scope:
    #   * others_all — ANY other marker (sibling OR foreign). Guards the FULL
    #     leftover sweep and the whole-server GRAPH.LIST bound: both act on
    #     the WHOLE server, so a sibling still running must not have its live
    #     graphs wiped or counted. Deferral to "last suite standing" keeps
    #     that meaning here (do NOT relax it).
    #   * others_foreign — markers NOT of this xdist run (a genuinely
    #     concurrent suite; with no run id, EVERY marker is foreign). Guards
    #     the per-session E2E-7 survivor gate below, which reads only OUR
    #     journal names and is therefore safe to run while a sibling is live.
    # Before this split, `-n` made every worker but the last see a sibling as
    # `others`, collapsing the per-session leak assertion to once-per-job
    # (#6136 defect 2).
    run_uid = _test_run_uid()
    others_all = [m for m in active_suite_markers()
                  if m.get("pid") != os.getpid()]
    others_foreign = [m for m in others_all
                      if not _is_sibling_marker(m, run_uid)]
    full = None
    if not others_all:
        try:
            full = _leftover_sweep(uri, skip_on_non_loopback=True)
        except Exception as exc:
            full = {"error": str(exc)}
            print(f"[server-graph-hygiene] leftover sweep failed: {exc}")
    if marker_path:
        try:  # noqa: SIM105
            os.remove(marker_path)
        except OSError:
            pass
    # E2E-7 bound (cycle-8 P2-11): while last suite standing, post-sweep
    # GRAPH.LIST must be < journal_size + constant — the sweep's GRAPH.DELETE
    # leaves only pre-existing/foreign graphs. SOFTENED from a hard assert
    # (divergence documented in the epic changelog): a pre-existing dev
    # docker with many non-test graphs must not fail the suite at teardown
    # (cycle-8 P2-3 — hygiene never fails the suite); a trip is logged loudly
    # and mirrored to the hygiene log so the E2E-7 leak stays visible.
    if not others_all and not own.get("skipped") \
            and full and full.get("full_sweep", False):
        try:
            with _sweep_proj(uri) as probe:
                graph_count = len(probe.db.list_graphs() or [])
            bound = journal_size + _SERVER_SWEEP_GRAPH_LIST_CONSTANT
            if graph_count >= bound:
                msg = (f"GRAPH.LIST {graph_count} >= journal size {journal_size} "
                       f"+ constant {_SERVER_SWEEP_GRAPH_LIST_CONSTANT} — "
                       f"journaled graphs were NOT all deleted (E2E-7 leak)")
                print(f"[server-graph-hygiene] WARNING: {msg}")
                try:
                    log_dir = os.environ.get("RUNNER_TEMP") \
                        or tempfile.gettempdir()
                    with open(os.path.join(log_dir, "server-hygiene-end.json"),
                              "w") as fh:
                        _json.dump({"graph_list": graph_count,
                                    "journal_size": journal_size,
                                    "bound": bound, "violation": msg},
                                   fh, indent=2)
                except Exception:
                    pass
        except Exception as exc:
            print(f"[server-graph-hygiene] GRAPH.LIST bound check skipped: {exc}")

    # ── E2E-7 gate (#3634 Task 5). A SIBLING of the bound-check `if` above and a
    # direct child of `if not others_foreign:` — the SIBLING-AWARE
    # last-suite-standing predicate (#6136): a genuinely concurrent suite
    # still defers it, a sibling xdist worker does NOT (its graphs are never
    # in our journal, so deferring to it would collapse this per-session
    # assertion to once-per-job). It gates ONLY on `not others_foreign` + the
    # three own-sweep flags, NEVER on the bound check's `full_sweep`
    # condition (P1-A, Task 5 review): nested inside that `if`, the gate was
    # DISABLED exactly when the leftover sweep failed or reported
    # full_sweep=False — i.e. precisely when cleanup was incomplete and
    # survivors are most likely. It must also stay OUTSIDE every `try` (an
    # AssertionError under a broad `except Exception` is swallowed and the
    # gate is vacuous). Short-circuit on `error` too: a sweep that RAISED
    # sets own={"error": ...} with no `failed` key, so `not own.get("failed")`
    # alone would run the gate over names a dead sweep left and red the suite
    # (violating cycle-8 P2-3).
    # The nesting is DELIBERATE (SIM102): the `if not others_foreign` node must
    # remain a distinct AST ancestor of the gate's Raise (its own guard), not
    # be folded into the three-flag condition — the placement is itself pinned
    # by tests/test_server_hygiene_gate.py.
    if not others_foreign:  # noqa: SIM102
        if not own.get("skipped") and not own.get("failed") and not own.get("error"):
            # P1-C (Task 5 review): the survivor probe is the ONLY unguarded
            # server call on the teardown path. Its failure (connection, auth,
            # maxmemory, LOADING, a stall) must print-and-continue like the
            # bound check above — an infra failure that reds the suite is
            # INDISTINGUISHABLE in CI from a real E2E-7 leak, the one signal
            # this gate exists to make unambiguous. Only the genuine leak
            # AssertionError below may raise from this block; a failed probe
            # leaves the leak count UNMEASURED (not zero), so no survivor
            # verdict is emitted from it.
            probe_ok = True
            live_names: set[str] = set()
            try:
                live_names = _live_graph_names(uri)
            except Exception as exc:
                probe_ok = False
                print(f"[server-graph-hygiene] E2E-7 survivor probe failed — "
                      f"gate skipped (infra skip, NOT a leak signal): {exc}")
            if not probe_ok:
                print("[server-graph-hygiene] E2E-7 leak count: UNMEASURED "
                      "(survivor probe failed — not a leak signal)")
            else:
                survivors = _owned_survivors(journal_names, live_names,
                                             _uri_default_graph_name())
                # D3 leak-count assertion (#5215): PER WORKER. Each xdist
                # worker owns a separate journal, so the count below covers
                # exactly the graphs THIS worker minted and is asserted zero
                # here rather than only in whichever worker happens to tear
                # down last. Stated as a count so the teardown log shows the
                # measurement, not just its verdict.
                leak_count = len(survivors)
                siblings = len(others_all) - len(others_foreign)
                print(f"[server-graph-hygiene] E2E-7 leak count: {leak_count} "
                      f"(journalled={len(journal_names)} live={len(live_names)} "
                      f"sibling_workers={siblings} "
                      f"foreign_suites={len(others_foreign)})")
                if survivors:
                    raise AssertionError(
                        f"E2E-7: {leak_count} owned journalled graph(s) survived "
                        f"the sweep: {sorted(survivors)}")


# ── Epic #1647 Task 4 (P2): session-start backend-identity tripwire ────────
def _poisoned_aof_hint_for_uri(uri: str) -> str | None:
    """#2961 recovery hint when the backend for ``uri`` shows a poisoned AOF.

    Diagnosis aid for the tripwire's failure path — never raises, never
    gates a green session, returns None whenever the state cannot be
    established (no Docker, no matching container, malformed URI).
    """
    from urllib.parse import urlparse
    try:
        port = urlparse(uri).port or 6379
    except ValueError:
        return None
    try:
        from tortoise.graph_delete_guard import diagnose_poisoned_aof
        return diagnose_poisoned_aof(port)
    except Exception:
        return None


@pytest.fixture(scope="session", autouse=True)
def _assert_backend_identity():
    """Epic #1647 E2E-6 tripwire: on docker-URI sessions, the session must
    be server mode — a dormant redirect would silently run the migrated
    suite on embedded and pass green. Cycle-2 P0-2: a non-loopback URI fails
    here, before ANY test writes. Cycle-2 P2-6: TORTOISE_TEST_EXPECT_URI=1
    (CI docker halves) fails a URI-less session instead of green-passing on
    the carve-out shape.

    Cycle-5 P1-4: the probe TRAVERSES THE REDIRECT. `from_uri` builds
    host-mode DIRECTLY, so `_is_embedded` is False on any reachable server
    regardless of redirect state: an inert redirect could never be detected
    (vacuous — the cycle-4 probe). The helper `_tripwire_probe()`
    (tests/test_tripwire.py) constructs via `path=` from a test_-named
    frame — `_caller_test_stem()` resolves to the non-exempt stem
    "test_tripwire", the redirect arms under URI + TEST_MODE, and
    `_is_embedded is False` IFF the redirect is armed — an inert redirect
    leaves the probe embedded and this assert fails at session start. An
    unreachable server raises during probe construction (the server-mode
    health check fails loud) — also a session failure, never a skip
    (D-4=A fail-closed).

    Records the observed backend into the session-scoped BackendIdentity
    record (tests._embedded.BACKEND_IDENTITY) so other conftest machinery
    (skip-guard, manifest, the Task 5 embedded_only hook) reads the lane
    without re-probing.

    Divergence note (deep-review Issue 4): the supported-URI gate is
    `is_db_uri` (scheme split on "://"), while the redirect's own gate is
    `_is_supported_uri_scheme` (split on ":") — a malformed value like
    "docker:foo" reads embedded here but the redirect refuses it at every
    construction (hostless → non-loopback RuntimeError). Fails closed
    either way (never a vacuous green); the predicate split is left
    untouched because is_db_uri is the wide seam predicate.
    """
    # #6073: run the probe BEFORE the check that connects, so an unresponsive
    # runtime is diagnosed instead of surfacing as a bare
    # `redis.exceptions.TimeoutError` (which reads like a diff regression).
    # pytest sets THIS fixture up before `_p4_uri_required` — not because of
    # declaration order, but because conftest fixtures are registered via
    # `dir()`, so the order is alphabetical plus dependencies.
    #
    # First statement of the body, deliberately: the `uri` local bound just
    # below holds the raw URI, credential included, and pytest's
    # `--showlocals` renders every local of every traceback frame.
    _assert_configured_db_answers(
        will_connect=_session_will_connect(os.environ.get("TORTOISE_DB_URI", "")))
    from tortoise.config import is_db_uri  # shared predicate
    uri = os.environ.get("TORTOISE_DB_URI", "")
    # VGATE P2-2: EXPECT_URI must fail not only on an UNSET URI but also on
    # a set-but-unsupported-scheme URI (postgres://... or a bare path) —
    # either way the session would run the embedded lane and green-pass on
    # the wrong backend (the exact vacuous-pass class EXPECT_URI exists to
    # close). is_db_uri() covers both: False for empty and for any
    # non-supported value.
    if os.environ.get("TORTOISE_TEST_EXPECT_URI") == "1" and not is_db_uri(uri):
        if not uri:
            pytest.fail(
                "TORTOISE_TEST_EXPECT_URI=1 but TORTOISE_DB_URI unset — the "
                "docker-half session must run against the server (epic #1647 "
                "E2E-6)")
        pytest.fail(
            f"TORTOISE_TEST_EXPECT_URI=1 but TORTOISE_DB_URI {uri!r} is not "
            f"a supported connection URI — the docker-half session must run "
            f"against the server (epic #1647 E2E-6)")
    if not uri or not is_db_uri(uri):
        # Embedded session (carve-out) — the tripwire is inert, but the
        # backend identity is still recorded for conftest machinery.
        from tests._embedded import BACKEND_IDENTITY
        BACKEND_IDENTITY.backend = "embedded"
        BACKEND_IDENTITY.uri = uri
        yield
        return
    if not _session_will_connect(uri):
        pytest.fail(
            f"TORTOISE_DB_URI {uri!r} is not loopback — refusing before "
            f"any test writes (epic #1647 D-4/P0-2); set "
            f"TORTOISE_TEST_ALLOW_REMOTE=1 to override")
    from tests._embedded import BACKEND_IDENTITY
    from tests.test_tripwire import _tripwire_probe
    try:
        probe = _tripwire_probe()  # cycle-5 P1-4: through the redirect, not around it
    except Exception as exc:
        # Re-review Issue 1: remove the session journal ONLY for
        # connection-class failures. On a dead/unreachable server the
        # redirect journaled the probe mint BEFORE the failed connect — the
        # graph never came to exist, and this session's sweeps cannot
        # connect to drop the entry (keep-on-partial would retain the
        # journal in ACTIVE_SUITES_DIR until a later docker session's stale
        # sweep). Classification note (cycle-3 re-review): the server-mode
        # health check swallows the raw redis exception and raises the
        # RuntimeError "DB health check failed...", so refused-connect,
        # dropped-SYN timeout, and mid-session server death ALL classify as
        # journal-removal — a graph that did come to exist before the
        # failure is bounded by the journal-independent last-suite-standing
        # leftover sweep (test_-prefixed, scope=None), so no leak. Only a
        # NON-server failure (a redirect bug on a reachable URI) keeps the
        # journal, letting the session-end/stale sweeps drain real mints.
        from redis.exceptions import (  # noqa: I001 (late, deliberate)
            ConnectionError as _RedisConnError,
            TimeoutError as _RedisTimeoutError,
        )
        _conn_class = (_RedisConnError, _RedisTimeoutError, OSError)
        if isinstance(exc, _conn_class) or (
                isinstance(exc, RuntimeError)
                and "health check failed" in str(exc)):
            # This is the ONE journal-removal site that does not consult the
            # instance binding, and deliberately so: it fires only on a
            # connection-class failure reaching the target, so the graphs never
            # came to exist there — there is no ownership to preserve, and the
            # binding would only say which endpoint refused. Every other removal
            # path is gated (`_stale_sweep`, `_session_end_own_sweep`).
            from tests._embedded import _remove_journal_file
            _remove_journal_file(os.environ.get("TORTOISE_TEST_JOURNAL_FILE", ""))
            # #2961: at this point a poisoned-AOF crash loop and a genuine
            # backend outage are INDISTINGUISHABLE — both surface as a
            # connection-class failure, and the poison path silently blocks
            # every verification run. When the backend's container log
            # shows the AOF-load signature, fail with the actionable
            # recovery steps instead of a bare connection error. Best-effort
            # only: no Docker / no matching container / a clean log leaves
            # the original failure untouched.
            _hint = _poisoned_aof_hint_for_uri(uri)
            if _hint:
                raise RuntimeError(f"{exc}\n\n{_hint}") from exc
        raise
    try:
        assert probe._is_embedded is False, (
            "backend-identity tripwire: server session but the probe is "
            "embedded — the redirect is INERT; the migrated suite would "
            "green-pass on the wrong backend (epic #1647 E2E-6)")
    finally:
        probe.close()
    BACKEND_IDENTITY.backend = "server"
    BACKEND_IDENTITY.uri = uri
    yield


@pytest.fixture(scope="session")
def backend_identity():
    """The recorded session backend (epic #1647 E2E-6) — which lane this
    session actually ran on, recorded by the session-start tripwire
    (_assert_backend_identity). Consumers read this instead of re-probing:
    backend == "server" when the tripwire's redirect-traversing probe ran
    server-mode, "embedded" on URI-less sessions. The record is also
    reachable as tests._embedded.BACKEND_IDENTITY for non-fixture conftest
    machinery."""
    from tests._embedded import BACKEND_IDENTITY
    return BACKEND_IDENTITY


@pytest.fixture(autouse=True)
def _reset_ip_rate_limits():
    """#498 register + #1081 signup IP limiters are in-memory per process and
    share one TestClient host across a module — reset both per test."""
    # P3-FIX-6: getattr-guard so the red phase (before _SIGNUP_BUCKETS exists)
    # does not ImportError the whole suite; also reset the R8 tracker
    # (order-dependent dedup flake guard — module-scoped testclient host).
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import _register_buckets
    _register_buckets.clear()
    signup_buckets = getattr(ha_mod, "_SIGNUP_BUCKETS", None)
    if signup_buckets is not None:
        signup_buckets.clear()
    # #1709: recovery limiter buckets (per-IP + per-token) are in-memory per
    # process and share the module-scoped TestClient host — reset per test.
    recover_buckets = getattr(ha_mod, "_RECOVER_BUCKETS", None)
    if recover_buckets is not None:
        recover_buckets.clear()
    recover_token_buckets = getattr(ha_mod, "_RECOVER_TOKEN_BUCKETS", None)
    if recover_token_buckets is not None:
        recover_token_buckets.clear()
    try:
        from tortoise.abuse import SIGNUP_TRACKER
        SIGNUP_TRACKER.reset()
    except (ImportError, AttributeError):
        pass
    try:
        from tortoise.abuse import RECOVERY_TRACKER
        RECOVERY_TRACKER.reset()
    except (ImportError, AttributeError):
        pass
    yield
    _register_buckets.clear()
    if signup_buckets is not None:
        signup_buckets.clear()
    if recover_buckets is not None:
        recover_buckets.clear()
    if recover_token_buckets is not None:
        recover_token_buckets.clear()
    try:
        from tortoise.abuse import SIGNUP_TRACKER
        SIGNUP_TRACKER.reset()
    except (ImportError, AttributeError):
        pass
    try:
        from tortoise.abuse import RECOVERY_TRACKER
        RECOVERY_TRACKER.reset()
    except (ImportError, AttributeError):
        pass


# ── Epic #1647 Task 5 (D-2=A): the embedded_only marker hook ──────────────
# The named helper lives in tests/_embedded.py (NOT conftest): an import via
# `tests.conftest` would re-execute conftest's top-level code mid-session
# (pytest loads conftest as the top-level `conftest` module; the
# namespace-package tests.conftest import is a SECOND instance that
# overwrites TORTOISE_TEST_SESSION and re-points the journal — review P0).
from tests._embedded import _embedded_only_skip  # noqa: E402


@pytest.fixture(autouse=True)
def _embedded_only_skip_hook(request):
    """Autouse D-2 skip: supported TORTOISE_DB_URI set + `embedded_only`
    marker present -> visible pytest.skip with the embedded-only reason.
    Delegates to the named helper `_embedded_only_skip` (cycle-5 P2-12) so
    the marker-semantics test drives the exact hook."""
    _embedded_only_skip(request)


# ── #5049 rule 4: process globals reset per test ──────────────────────────
# A test verdict must not depend on process state an earlier test left behind.
# `tortoise.embedded_lifecycle._atexit_deadline` is a once-armed clock (#4913):
# the first mid-run seam call anchors a 30 s budget that is never re-armed, so a
# later test that asserts the seam closed a server reads it as SPENT and takes
# the budget short-circuit (which returns "handled" while leaving the server
# RUNNING). `tests/test_embedded_lifecycle.py` already worked around this
# per-module (#4879); this is the same reset applied suite-wide, and it is the
# authoritative home. The reset runs BEFORE every test (so an inherited armed
# clock can never reach a test body) and after. `TORTOISE_API_URL` is deleted
# too: on a fleet shell it makes the suite non-hermetic — the ask lane fails
# loud on it (`ask_lane.py:438,848`) and the commit client routes to it
# (`sdk.py` `_post_commit`). `monkeypatch` restores the env after the test.
# The `tests._verdict` import is module level (and registered in
# SHARED_MODULES) so a change to the contract runs the full matrix
# (`test_ci_selection.py::test_every_conftest_module_level_tests_import_is_shared`).
from tests._verdict import (  # noqa: E402
    AMBIENT_ENV_GLOBALS,
    reset_process_globals,
)

#: The window the SUITE opens `_CAPTURE_ACK_DEADLINE_S` to. Deliberately far larger
#: than any real capture, because the grace is anchored on ARRIVAL and must survive a
#: COLD record phase: measured 2026-11-22 on this box, the first capture in a process
#: reached the join with `arrival_age = 123.6 s`. A window below that is already spent
#: when the join starts, so the ACK defers and a pre-existing in-budget assertion reds.
_CAPTURE_ACK_WINDOW_S = 300.0


@pytest.fixture(autouse=True)
def _capture_ack_window_is_deterministic(monkeypatch):
    """#14232: the suite pins the IN-BUDGET capture, never the deferral.

    The handler joins the extraction for at most ``_CAPTURE_ACK_DEADLINE_S``
    (0.5 s in production, anchored on arrival and clamped to half the transport
    bound) and answers with the
    async `accepted` receipt when the join misses. Whether the join misses on a
    given run is a question about MACHINE LOAD — the offline `MockModel` seam's
    whole capture measured 0.008 s to 0.95 s on one host depending on the test
    that preceded it — so leaving the production window in place would make every
    pre-existing "the POST body reports what was extracted" assertion a wall-clock
    race. `#5049` rule 1 forbids exactly that: a deadline expiry may not produce a
    verdict about the code under test.

    So the window is opened for the whole suite AND the clamp is opened with it
    (`_capture_ack_ceiling_s` is overridden below), so the join is genuinely
    unbounded here. Both halves are load-bearing: opening only the window, as an
    earlier cut of this fixture did at 30 s, left the production clamp
    `min(30.0, _TRANSPORT_WAIT_BOUND_S / 2.0)` = **5 s** in force, which is shorter
    than a cold `build_master_list` (~12 s; measured), so the rows this fixture
    exists to protect still raced a deadline on a cold shard — review round 5. The
    deferral is exercised WHERE IT IS THE PROPERTY — `tests/test_14232_ingest_ack_split.py`
    commutes this same value to 0 for the ack-path tests. Nothing in the product
    reads this constant differently; it is the test substrate that must not race.

    ⛔ THE WINDOW MUST COVER THE **RECORD** PHASE, not only the extraction. The
    grace is anchored on ARRIVAL (`_capture_ack_grace_s`), so by the time the join
    is reached the record phase has already spent part of it — and a COLD one is
    expensive: measured on this box 2026-11-22, the first capture in a process had
    `arrival_age = 123.6 s` at the join, which is a spent window at ANY deadline
    below that and defers the ACK. That is how
    `test_hosted_api.py::TestSessionCapture::test_capture_session_returns_expected_shape`
    (a pre-existing row asserting the in-budget receipt) reds — measured RED
    identically with the pre-change 5 s clamp and with 30 s, so it was never the
    clamp alone. `_CAPTURE_ACK_WINDOW_S` therefore carries a cold-start margin.
    """
    module = sys.modules.get("tortoise.hosted_api")
    if module is not None:
        monkeypatch.setattr(module, "_CAPTURE_ACK_DEADLINE_S",
                            _CAPTURE_ACK_WINDOW_S)
        # ⛔ THE CLAMP IS OPENED WITH THE WINDOW, or the sentence above is false.
        # The production clamp is `min(window, half the transport bound)`, i.e.
        # `min(300.0, 5.0) = 5.0` — five seconds of wall clock in front of every
        # "the POST body reports what was extracted" assertion in the suite. The
        # seam is ONE function so this stays a single override, and it reads the
        # LIVE deadline so a row that pins the deadline itself (`_force_join`) still
        # gets the value it pinned rather than this fixture's window.
        monkeypatch.setattr(module, "_capture_ack_ceiling_s",
                            lambda: module._CAPTURE_ACK_DEADLINE_S)
        # A tail left pending by a torn-down loop can never run again (its loop is
        # gone), so holding a strong reference to it only makes the registry lie
        # about what is live.
        module._CAPTURE_TAIL_TASKS.clear()
    yield
    if module is not None:
        module._CAPTURE_TAIL_TASKS.clear()


@pytest.fixture(autouse=True)
def _process_global_isolation(monkeypatch):
    """#5049 rule 4: reset declared process globals + ambient env per test."""
    reset_process_globals()
    for var in AMBIENT_ENV_GLOBALS:
        monkeypatch.delenv(var, raising=False)
    yield
    reset_process_globals()
    _reset_hosted_registry_probe()


def _reset_hosted_registry_probe() -> None:
    """#4661: drop the hosted API's cached registry probe between tests.

    That probe is a PROCESS-LIFETIME connection (that is its purpose), so
    without this reset a test that monkeypatches `_make_sdk`/`TortoiseSDK`
    would inherit a handle an earlier test built — the #5049 order-dependence
    class. Lazy `sys.modules` lookup: a test that never imported `hosted_api`
    pays one dict read, not an import.
    """
    module = sys.modules.get("tortoise.hosted_api")
    if module is None:
        return
    module._reset_registry_probe_sdk()


# ── #3695 / #5477: the provider gate is CODE, not a property of the box ───
# A test whose premise is "no provider is configured" is asserting on the
# ambient shell unless it scrubs EVERY key the routing resolvers honour — and
# that set GROWS with the product. #1549 added VENICE_API_KEY to the extractor
# rotation; every test that scrubbed a hand-written DEEPSEEK/OPENROUTER list
# silently became machine-dependent, so six provider-gate tests went RED on a
# venice-configured box (#3695; four of them re-reported as #5477) while
# staying green in CI. The repair is deliberately NOT a longer literal: the
# set is DERIVED from the two registries the code actually reads, so a fourth
# provider cannot re-open the hole.
#
#   * ``model_adapters._PROVIDER_KEY_ENV`` — the v2 extractor/ask resolvers
#     (this is the half that carries VENICE_API_KEY)
#   * ``hosted_api._llm_provider_keys()`` — the hosted/SDK lane gate, itself
#     derived from ``ingest._PROVIDERS`` + ``analyze._LLM_PROVIDERS``
#
# Both are production derivations, so this helper holds no key literal of its
# own. (Cross-check: the eval-keys wrapper pin,
# ``test_run_with_eval_keys.py::test_managed_keys_match_the_code_registries``,
# pins the same union to tools/run-with-eval-keys.sh.)
def provider_key_envs() -> tuple[str, ...]:
    """Every provider API-key env var the routing/tests gates consult.

    Delegates to ``tests/_provider_env.py`` — the ONE copy of the
    ``_llm_provider_keys() | _PROVIDER_KEY_ENV.values()`` derivation. Imported
    lazily on purpose: a module-level ``from tests._provider_env import …`` in
    this file would be a second conftest shared-module edge to register
    (``test_ci_selection.py::test_every_conftest_module_level_tests_import_is_shared``),
    and the helper is stdlib-only with its own lazy tortoise imports, so there
    is nothing to gain by hoisting it.
    """
    from tests._provider_env import provider_key_envs as _derived

    return _derived()


#: Selector/override env vars that re-shape the resolved route WITHOUT a key:
#: an explicit provider names one key and fails closed on a mismatch, a mode
#: pins a lane, an extract-model override pins the model. An ambient value in
#: any of them is the same hazard as an ambient key (a lane shell that exports
#: TORTOISE_SESSION_EXTRACTOR would redden these tests for a reason that is not
#: the diff).
_PROVIDER_ROUTING_ENVS: tuple[str, ...] = (
    "TORTOISE_EXTRACTOR_PROVIDER",
    "TORTOISE_ASK_PROVIDER",
    "TORTOISE_EXTRACT_MODEL",
    "TORTOISE_SESSION_EXTRACTOR",
    "TORTOISE_SESSION_LLM_MOCK",
)


@pytest.fixture()
def no_provider_keys(monkeypatch):
    """#3695: make a test's provider environment hermetic and explicit.

    Request it wherever the test's premise is "no provider is configured" —
    the gate, the resolved route AND the pool shape all read this env, so a
    test without it is asserting on the machine. A test that then needs a key
    (or a routing override) sets it AFTER requesting this fixture; pytest
    runs fixtures before the test body, so that is the correct order.

    ⚠️ ORDERING IS LOAD-BEARING against SIBLING FIXTURES that set this same
    env. pytest instantiates same-scope fixtures in signature order, so the
    scrub lands where the request sits relative to them:

    * ``(monkeypatch, client, no_provider_keys)`` — the hosted ``client``
      fixtures set TORTOISE_SESSION_LLM_MOCK=1 during setup; placing this
      fixture AFTER them scrubs that seam too, which is what a genuinely
      keyless test wants.
    * ``(monkeypatch, no_provider_keys, client)`` — the seam survives, for a
      test that needs a KEYED leg before it goes keyless in the body (e.g.
      ``test_metering_counts_a_grown_keyless_recapture``).

    Match the position to the premise rather than assuming either.

    Returns the scrubbed names so a pin can prove the set is complete.
    """
    scrubbed = (*provider_key_envs(), *_PROVIDER_ROUTING_ENVS)
    for var in scrubbed:
        monkeypatch.delenv(var, raising=False)
    return scrubbed


# ── #1930: ambient TORTOISE_PACKS_DIR isolation ───────────────────────────
# The pack-dir env leg (epic #1891 WF-2) makes the whole suite
# ambient-env-sensitive: a developer/CI/operator machine that exports
# TORTOISE_PACKS_DIR must never silently redirect pack resolution in ANY
# test module. Cleared per test so caplog warn assertions are deterministic
# regardless of ordering (the warn-once sentinel is module-level).
@pytest.fixture(autouse=True)
def _packs_env_isolation(monkeypatch):
    """#1930: reset pack-resolution env + module state before each test.

    TORTOISE_PACKS_DIR is deleted unless a test sets it explicitly
    (monkeypatch restores after). domain_loader module state (_registry /
    _env_fallback_key / _PACKS_DIR) and the warn-once sentinel are reset so
    no test leaks pack-resolution state into the next.
    """
    monkeypatch.delenv("TORTOISE_PACKS_DIR", raising=False)
    import tortoise.pack_registry as pack_registry
    from tortoise import domain_loader
    domain_loader._registry = None
    domain_loader._env_fallback_key = None
    domain_loader._PACKS_DIR = None
    getattr(pack_registry, "_WARN_ONCE", set()).clear()
    yield
    domain_loader._registry = None
    domain_loader._env_fallback_key = None
    domain_loader._PACKS_DIR = None


# ── #3818 (P1-2): ambient CODEX_HOME isolation ───────────────────────────
# `capture_install.codex_home()` honors `$CODEX_HOME` for the whole tree, so a
# developer/CI/operator machine that exports it would send every direct
# `install_capture("codex", home=...)` — and every codex test in the suite —
# into the REAL `~/.codex` (the probe run wrote hooks.json +
# hooks/tortoise-session-end.sh there). Cleared per test so no codex test can
# mutate the machine it runs on; the sentinel is what the guard test in
# test_codex_capture_hook.py reads to prove the scrub ran.
@pytest.fixture(autouse=True)
def _codex_home_isolation(monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("TORTOISE_TEST_CODEX_HOME_SCRUBBED", "1")
    yield


# ── #3819 (P1-2): ambient CURSOR_HOME isolation ───────────────────────────
# Cursor has NO config-dir env var (verified: `CURSOR_HOME` appears nowhere in
# Cursor 3.20.21's bundle; it reads `~/.cursor/hooks.json`), so the resolver
# never consults one.  The scrub is DEFENSE-IN-DEPTH: a future code path that
# reintroduced an env-scoped Cursor root cannot silently redirect an install
# away from the real `~/.cursor` during an unrelated test.  It is NOT itself
# the guard — no test can observe a property the code does not consult.  The
# guard that CAN go red is
# `test_no_cursor_test_can_reach_the_real_cursor_store` in
# test_cursor_capture_hook.py, which re-introduces an ambient `CURSOR_HOME`
# (aimed at the live store) and asserts the resolved root is still under the
# tmp tree.
@pytest.fixture(autouse=True)
def _cursor_home_isolation(monkeypatch):
    monkeypatch.delenv("CURSOR_HOME", raising=False)
    yield


# ── #17287: ambient GROK_HOME isolation ───────────────────────────────────
# `hook_install.grok_home()` honors `$GROK_HOME` for the Cursor companion
# registration (`$GROK_HOME/hooks/tortoise.json`), so a developer/CI/operator
# machine that exports it would send every direct `install_capture("cursor",
# home=...)` — and every cursor test in the suite — into the REAL `$GROK_HOME`.
# Cleared per test so no cursor test can mutate the machine it runs on; the
# sentinel is what the guard test in test_cursor_capture_hook.py reads to prove
# the scrub ran.
@pytest.fixture(autouse=True)
def _grok_home_isolation(monkeypatch):
    monkeypatch.delenv("GROK_HOME", raising=False)
    monkeypatch.setenv("TORTOISE_TEST_GROK_HOME_SCRUBBED", "1")
    yield


@pytest.fixture(autouse=True)
def _disable_embedder_autowarmup(monkeypatch):
    """#2952: keep the engine-init embedder warm-up out of the test suite.

    ``TortoiseSDK._get_proj`` starts a daemon warm-up thread (best-effort,
    #2952 (B)). Unstubbed tests would otherwise trigger a real HF model load
    in the background, and a failed load would emit WARNING noise into
    ``caplog`` assertions. Tests that exercise the warm-up call it directly
    (with a stubbed ``EmbeddingModel.get``).

    #7809: the flag now also gates the hosted lifespan pre-warm
    (``tortoise.hosted_api._lifespan``), which previously ignored it and
    leaked a real embedder load into the next test.
    """
    monkeypatch.setenv("TORTOISE_EMBEDDER_WARMUP", "0")
    yield


# ── #7816: the audit JSONL fallback never lands in the real $HOME ─────────
# `hosted_api` builds a module-level `AuditLogger` at IMPORT. The logger's
# Tier-2 JSONL fallback resolves `$HOME/.tortoise/audit_fallback.jsonl`, so
# any test that reaches an audit write without a Postgres DSN appended into
# the developer's REAL `$HOME` — the logger was constructed at import, before
# any per-test HOME fixture, and had frozen that path. The library now
# resolves the path at WRITE time (#7816); this fixture pins the fallback
# directory to the per-test tmp tree, so a normal pytest run cannot write an
# `audit_fallback.jsonl` into the real `$HOME` at all. Deliberately scoped to
# the audit fallback (NOT a blanket HOME redirect): tests that legitimately
# consult the ambient `$HOME` keep the value they expect.
@pytest.fixture(autouse=True)
def _isolated_audit_fallback_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_AUDIT_FALLBACK_DIR", str(tmp_path / ".tortoise"))
    yield


# ── #4387 item 2: hermetic egress BY DESIGN, not by accident of DNS ───────
#
# Two product paths build a default httpx client and therefore leave the
# process the moment SUPABASE_URL names a real host:
#   * the analytics sink — POST {SUPABASE_URL}/rest/v1/analytics_events
#     (tortoise/hosted_api.py::_track_analytics_event);
#   * the JWKS cold pre-warm — GET {SUPABASE_URL}/auth/v1/.well-known/
#     jwks.json (tortoise/session_auth.py::_fetch_jwks, driven from
#     tortoise/hosted_api.py::_first_contact_prewarm at app startup).
# Neither was stubbed suite-wide, so the test files that set SUPABASE_URL +
# SUPABASE_SERVICE_ROLE_KEY were hermetic only because test.supabase.co /
# x.supabase.co / testref.supabase.co happen to be NXDOMAIN. A wildcard A
# record, a resolver that answers with a parking page, or one typo in a
# fixture URL would turn all of them into live callers at once.
#
# The guard patches the two CONCRETE httpx transports — the narrowest seam
# that still exercises the real request-building code (URL join, headers,
# JSON encoding). It deliberately does NOT patch the client classes, so tests
# that install their own `httpx.Client` stub (the recording pattern at
# tests/test_analytics_write_path_resolution.py:_CapturingClient and
# tests/test_analytics_fallback_alert.py:_StubClient) keep observing exactly
# what they observed before. Transport subclasses a test builds directly
# (httpx.MockTransport, the ASGI transport behind starlette's TestClient,
# tests/_github_mock.py:MockGitHubTransport) are different classes and are
# never touched — they are already hermetic.
#
# SCOPE: BOTH HTTP stacks the product can reach — `httpx`'s transports and (since
# fastmcp 4 / mcp 2) the `httpx2` fork's. The fork is a SEPARATE class hierarchy
# (`httpx2.HTTPTransport is not httpx.HTTPTransport`), so patching only `httpx`
# left every `tortoise/mcp_client` call — which is `httpx2` end to end under
# fastmcp 4 — leaving the process unguarded, silently (#15311 review). The
# `requests` stack (urllib3) and `urllib.request` are guarded too, at
# `requests.adapters.HTTPAdapter.send` and `urllib.request.OpenerDirector.open`
# — the narrowest seam that still lets a test replace the whole call (a
# monkeypatched `Session.post` / `urlopen` bypasses the guard, as it should).
# That closes the callers in tortoise/model_adapters.py,
# tortoise/session_indexer.py, tortoise/sdk.py and the urllib.request callers
# that were still hermetic by accident of DNS.
#
# Policy, in order:
#   1. @pytest.mark.live / @pytest.mark.integration items reach the real
#      network by design (the #1787 probes, the Resend integration test);
#      `_hermetic_egress_live_bypass` flips `allow_live` for them.
#   2. loopback is delegated to the real transport — the suite boots local HTTP
#      servers (e.g.
#      tests/test_supabase_control.py::test_real_client_survives_multiple_queries)
#      and the hosted e2e suite serves JWKS from 127.0.0.1. Loopback is decided
#      by ADDRESS (127.0.0.0/8, ::1) plus the one exact name `localhost` — never
#      by a host STRING suffix. `*.localhost` is reserved for loopback by RFC
#      6761, but honouring it would hand the classification to the OS resolver,
#      which is the accident-of-DNS this guard exists to remove, so it is
#      blocked (fail-closed) like any other unknown name. `127.evil.example`
#      is the same class of slip and gets the same answer.
#   3. the two known test endpoints are served from memory and recorded. The
#      match is method + path on ANY host — deliberately, so a fixture's
#      made-up host is served (test_analytics_post_is_served_by_the_stub_and_
#      recorded pins host=hermetic-guard.invalid). It is a WIRE stub, not a
#      host allow-list: the product's request-building still runs in full, and
#      the call is recorded under its kind so a test can assert the payload. The
#      JWKS stub answers the 503 a missing upstream produces — deliberately
#      NOT a healthy 200: a canned 200 would flip the process-global
#      `session_auth._jwks` cache from cold to warm and change every
#      fail-closed session-auth surface in the suite, and a canned EMPTY 200
#      would be the exact #2922 misreport ("0 usable keys" during a transport
#      outage). The stub is deterministic, not a fabricated upstream. (This wire
#      stub is on the httpx seams only; `requests`/`urllib` implement 1/2/4.)
#   4. anything else raises the stack's own connection error (httpx.ConnectError,
#      requests.exceptions.ConnectionError, urllib.error.URLError) — the same
#      class blocked egress produces — and is recorded. It is raised, not
#      test-failing: the #4387 item 3 call sites (Resend / GitHub send paths)
#      swallow transport errors by design, so blocking them behaves exactly as
#      blocked egress does while a call site that lets the error escape fails
#      loudly. Stubbing those call sites is #4387 item 3, not this change.
_HERMETIC_ANALYTICS_PATH = "/rest/v1/analytics_events"
_HERMETIC_JWKS_PATH = "/auth/v1/.well-known/jwks.json"
# Bracketed IPv6 is deliberately NOT a member (#4387 review): httpx strips the
# brackets before the host reaches the guard, so `httpx.Request("GET",
# "http://[::1]/x").url.host == "::1"` — a `"[::1]"` entry can never match and
# would read as coverage that does not exist. The `::1` address is covered by
# the `ipaddress` range test in `_hermetic_is_loopback`, and `localhost` is the
# one non-address spelling honoured (policy 2).
_HERMETIC_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_HERMETIC_NETWORK_MARKERS = ("live", "integration")
_HERMETIC_CALL_CAP = 2000

_hermetic_logger = logging.getLogger("tortoise.tests.egress")


class _HermeticEgressTarget:
    """Minimal request-shaped record for a non-httpx egress attempt."""

    __slots__ = ("host", "method", "path", "transport", "url")

    def __init__(self, method, url, transport):
        self.method = (method or "GET").upper()
        self.url = url
        parts = urlsplit(url)
        self.host = parts.hostname
        self.path = parts.path
        self.transport = transport

    def __repr__(self):  # pragma: no cover — debug aid
        return f"<{self.transport} {self.method} {self.url}>"


class _HttpxEgressCall:
    """One request observed at the #4387 transport guard."""

    __slots__ = ("host", "kind", "method", "path", "request", "transport",
                 "url")

    def __init__(self, kind, request, transport):
        self.kind = kind
        self.request = request
        if isinstance(request, _HermeticEgressTarget):
            self.method = request.method
            self.url = request.url
            self.host = request.host
            self.path = request.path
        else:
            self.method = request.method
            self.url = str(request.url)
            self.host = request.url.host
            self.path = request.url.path
        self.transport = transport

    def __repr__(self):  # pragma: no cover — debug aid
        return f"<{self.kind} {self.method} {self.url} via {self.transport}>"


class _HermeticEgress:
    """Recorder + policy state for the #4387 transport guard."""

    def __init__(self):
        self.calls = []
        self.allow_live = False
        self.recording = False

    def clear(self):
        self.calls = []

    def _record(self, kind, request, transport):
        # Quiet unless a test opted in via `hermetic_egress` (#4387 review): the
        # recorder is a process global, and nothing but an opted-in test ever
        # clears it, so without this gate EVERY test appended to the list an
        # opted-in test asserts on. Blocking and answering are unaffected — only
        # the observation is suppressed.
        #
        # This narrows the window; it does NOT close it. A straggling off-loop
        # request (#4608) that lands AFTER `recording` flips is recorded like any
        # other, whatever its kind — so there is no kind the gate exempts. The
        # guard tests compensate only where the host identifies the call: their
        # analytics, JWKS and blocked counts filter to the host that test itself
        # used, and their `loopback` check is a membership test on that same
        # host. A straggler aimed at the SAME host stays indistinguishable from
        # the test's own call; attributing a call to its originator is not
        # something this recorder can do.
        if not self.recording:
            return
        if len(self.calls) < _HERMETIC_CALL_CAP:
            self.calls.append(_HttpxEgressCall(kind, request, transport))

    @property
    def analytics_posts(self):
        return [c for c in self.calls if c.kind == "analytics"]

    @property
    def jwks_gets(self):
        return [c for c in self.calls if c.kind == "jwks"]

    @property
    def blocked(self):
        return [c for c in self.calls if c.kind == "blocked"]

    @property
    def loopback(self):
        return [c for c in self.calls if c.kind == "loopback"]


_HERMETIC_EGRESS = _HermeticEgress()
# `handle_request` is a plain function on the transport class, so this is a
# METHOD patch, not an instance patch — it covers the default transport AND
# every proxy mount httpx builds from HTTP(S)_PROXY, which an `_init_transport`
# seam would miss (the proxy mounts come from `_init_proxy_transport`).
_ORIGINAL_SYNC_HANDLE_REQUEST = httpx.HTTPTransport.handle_request
_ORIGINAL_ASYNC_HANDLE_ASYNC_REQUEST = httpx.AsyncHTTPTransport.handle_async_request

# fastmcp 4 moved its whole HTTP stack to `httpx2`, a top-level FORK of httpx with
# its own transport classes — so the MCP client's egress does NOT pass through the
# `httpx` methods patched above. Guarding only one of the two stacks is the
# silent-coverage-loss this file's SCOPE paragraph exists to prevent, so both are
# patched with the SAME policy and record into the SAME recorder. Optional import:
# a box without fastmcp 4 has no `httpx2`, and there is nothing to guard there.
try:  # pragma: no cover - the guard test exercises the installed branch
    import httpx2 as _httpx2
except ImportError:  # pragma: no cover
    _httpx2 = None

# The fork's own pristine methods, captured (like the httpx pair above) so the
# uninstall is an exact restore rather than a re-import.
_ORIGINAL_HTTPX2_SYNC_HANDLE_REQUEST = (
    _httpx2.HTTPTransport.handle_request if _httpx2 is not None else None)
_ORIGINAL_HTTPX2_ASYNC_HANDLE_ASYNC_REQUEST = (
    _httpx2.AsyncHTTPTransport.handle_async_request
    if _httpx2 is not None else None)

# `requests` (urllib3) and `urllib.request` — the two other HTTP stacks the
# product uses. Optional import for requests so a minimal env still installs
# the httpx guard; urllib is stdlib.
try:  # pragma: no cover - the guard test exercises the installed branch
    import requests as _requests
    from requests.adapters import HTTPAdapter as _RequestsHTTPAdapter

    _ORIGINAL_REQUESTS_ADAPTER_SEND = _RequestsHTTPAdapter.send
except ImportError:  # pragma: no cover
    _requests = None
    _RequestsHTTPAdapter = None
    _ORIGINAL_REQUESTS_ADAPTER_SEND = None

_ORIGINAL_OPENER_OPEN = urllib.request.OpenerDirector.open


def _hermetic_is_loopback(host):
    if not host:
        return False
    if host in _HERMETIC_LOOPBACK_HOSTS:
        return True
    # Parse, do not pattern-match (#4387 review). A STRING test fails OPEN on
    # exactly the shapes this guard exists to catch: `host.startswith("127.")`
    # delegated `127.evil.example`, and `host.endswith(".localhost")` delegated
    # every `*.localhost` name — each handing the classification to the OS
    # resolver. `ipaddress.ip_address()` is the actual range test; the exact
    # name `localhost` is the only non-address spelling honoured (policy 2).
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _hermetic_canned_response(request, lib=httpx):
    """(kind, response) for an endpoint the suite stubs; (None, None) else.

    ``lib`` is the stack the request arrived on. The response must be built by
    THAT library: the transport hands it straight back to its own client, and the
    fork's client validates against its own classes — synthesising an
    ``httpx.Response`` for an ``httpx2`` transport would be a stub that answers in
    the wrong type, which the fork's client may accept today and reject tomorrow.
    """
    method = request.method.upper()
    path = request.url.path
    if method == "POST" and path.endswith(_HERMETIC_ANALYTICS_PATH):
        return "analytics", lib.Response(201, content=b"", request=request)
    if method == "GET" and path.endswith(_HERMETIC_JWKS_PATH):
        return "jwks", lib.Response(
            503,
            json={"message": "no JWKS upstream in the hermetic test suite "
                             "(#4387)"},
            request=request,
        )
    return None, None


def _hermetic_blocked(request, transport, lib=httpx):
    message = _hermetic_blocked_message(
        request.method, str(request.url), transport)
    _HERMETIC_EGRESS._record("blocked", request, transport)
    _hermetic_logger.warning(message)
    return lib.ConnectError(message, request=request)


def _hermetic_redact_url(url):
    """Drop URL userinfo from a message before it reaches logs/tests."""
    text = str(url)
    try:
        parts = urlsplit(text)
        if parts.username is None and parts.password is None:
            return text
        try:
            port = parts.port
        except ValueError:
            port = None
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{port}" if port else host
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query,
                           parts.fragment))
    except ValueError:
        return "<redacted-url>"


_HF_OFFLINE_TRUTHY = frozenset({"1", "ON", "YES", "TRUE"})


def _hf_offline_env_is_true():
    """huggingface_hub's own latch: HF_HUB_OFFLINE, else TRANSFORMERS_OFFLINE."""
    raw = (os.environ.get("HF_HUB_OFFLINE")
           or os.environ.get("TRANSFORMERS_OFFLINE") or "")
    return raw.upper() in _HF_OFFLINE_TRUTHY


def _hermetic_blocked_message(method, url, transport):
    return (
        "hermetic egress guard (#4387): blocked a real network request to "
        f"{method} {_hermetic_redact_url(url)} from {transport} — the test "
        "suite allows only loopback (the httpx seams also stub the "
        "analytics/JWKS endpoints). Mark the test @pytest.mark.live (or "
        "@pytest.mark.integration) if it genuinely needs the network."
    )


def _hermetic_dispatch_sync(request, transport, delegate, lib=httpx):
    # `allow_live` is checked BEFORE the loopback test so a live item's real
    # (non-loopback) egress is never recorded as `loopback` (#4387 review).
    if _HERMETIC_EGRESS.allow_live:
        return delegate()
    if _hermetic_is_loopback(request.url.host):
        _HERMETIC_EGRESS._record("loopback", request, transport)
        return delegate()
    kind, response = _hermetic_canned_response(request, lib)
    if response is not None:
        _HERMETIC_EGRESS._record(kind, request, transport)
        return response
    raise _hermetic_blocked(request, transport, lib)


async def _hermetic_dispatch_async(request, transport, delegate, lib=httpx):
    # Same split as the sync arm: `loopback` must mean loopback.
    if _HERMETIC_EGRESS.allow_live:
        return await delegate()
    if _hermetic_is_loopback(request.url.host):
        _HERMETIC_EGRESS._record("loopback", request, transport)
        return await delegate()
    kind, response = _hermetic_canned_response(request, lib)
    if response is not None:
        _HERMETIC_EGRESS._record(kind, request, transport)
        return response
    raise _hermetic_blocked(request, transport, lib)


def _hermetic_handle_request(self, request):
    return _hermetic_dispatch_sync(
        request, "httpx.HTTPTransport",
        lambda: _ORIGINAL_SYNC_HANDLE_REQUEST(self, request))


async def _hermetic_handle_async_request(self, request):
    return await _hermetic_dispatch_async(
        request, "httpx.AsyncHTTPTransport",
        lambda: _ORIGINAL_ASYNC_HANDLE_ASYNC_REQUEST(self, request))


# The `httpx2` fork's handlers. Separate module-level functions (not a factory)
# so their `__qualname__` stays a stable pin — `tests/test_hermetic_egress_guard.py`
# asserts at COLLECTION time that the guard is installed, and a closure would
# give it `_hermetic_handlers.<locals>.…` instead of a name it can name.
def _hermetic_handle_httpx2_request(self, request):
    return _hermetic_dispatch_sync(
        request, "httpx2.HTTPTransport",
        lambda: _ORIGINAL_HTTPX2_SYNC_HANDLE_REQUEST(self, request), _httpx2)


async def _hermetic_handle_httpx2_async_request(self, request):
    return await _hermetic_dispatch_async(
        request, "httpx2.AsyncHTTPTransport",
        lambda: _ORIGINAL_HTTPX2_ASYNC_HANDLE_ASYNC_REQUEST(self, request), _httpx2)


def _hermetic_requests_send(self, request, *args, **kwargs):
    """#4387: block non-loopback `requests` egress at the adapter transport."""
    if _HERMETIC_EGRESS.allow_live:
        return _ORIGINAL_REQUESTS_ADAPTER_SEND(self, request, *args, **kwargs)
    transport = "requests.HTTPAdapter"
    target = _HermeticEgressTarget(request.method, request.url or "", transport)
    if _hermetic_is_loopback(target.host):
        _HERMETIC_EGRESS._record("loopback", target, transport)
        return _ORIGINAL_REQUESTS_ADAPTER_SEND(self, request, *args, **kwargs)
    message = _hermetic_blocked_message(
        target.method, target.url, transport)
    _HERMETIC_EGRESS._record("blocked", target, transport)
    _hermetic_logger.warning(message)
    raise _requests.exceptions.ConnectionError(message, request=request)


def _hermetic_opener_open(self, fullurl, data=None,
                          timeout=socket._GLOBAL_DEFAULT_TIMEOUT):
    """#4387: block non-loopback `urllib.request` egress at the opener seam."""
    if _HERMETIC_EGRESS.allow_live:
        return _ORIGINAL_OPENER_OPEN(self, fullurl, data, timeout)
    if isinstance(fullurl, str):
        url, method = fullurl, "GET"
    else:
        url = getattr(fullurl, "full_url", str(fullurl))
        get_method = getattr(fullurl, "get_method", None)
        method = get_method() if callable(get_method) else "GET"
    parts = urlsplit(url)
    # stdlib urllib does not handle URL userinfo safely: a port-less URL
    # raises InvalidURL echoing the password, and a port-bearing one resolves
    # the credential-laden host. Intercept before classification so no
    # credential reaches DNS or a guard message.
    if parts.username is not None or parts.password is not None:
        raise http.client.InvalidURL(
            "urllib.request does not accept URL userinfo")
    # Only local, non-network schemes are outside this guard's surface; `ftp:`
    # is network egress (its handler opens a socket) and gets the policy below.
    if parts.scheme in ("file", "data"):
        return _ORIGINAL_OPENER_OPEN(self, fullurl, data, timeout)
    transport = "urllib.request.OpenerDirector"
    target = _HermeticEgressTarget(method, url, transport)
    if _hermetic_is_loopback(parts.hostname):
        _HERMETIC_EGRESS._record("loopback", target, transport)
        return _ORIGINAL_OPENER_OPEN(self, fullurl, data, timeout)
    message = _hermetic_blocked_message(target.method, url, transport)
    _HERMETIC_EGRESS._record("blocked", target, transport)
    _hermetic_logger.warning(message)
    raise urllib.error.URLError(message)


# #4387 review: the guard is installed at CONFIGURE time, not from the
# session-scoped fixture. A fixture is too late — pytest imports every test
# module (and sub-conftest) during COLLECTION, before the first fixture runs,
# so module-level or collection-time egress (including the `--collect-only`
# invocation that emits the skip-guard manifest) would run unguarded. The
# previous "in place before ANY test" was true of test EXECUTION only.
#
# Reference-counted rather than a boolean (#4387 review): an in-process nested
# pytest session (pytester, or a test that calls `pytest.main()`) would
# otherwise have its own `pytest_unconfigure` restore the pristine transports
# while the OUTER session's remaining tests are still to run — silently
# disarming the guard for the rest of the run.
_HERMETIC_GUARD_DEPTH = 0


def _install_hermetic_egress_guard():
    """Patch the concrete transports of BOTH HTTP stacks; idempotent, ref-counted."""
    global _HERMETIC_GUARD_DEPTH
    _HERMETIC_GUARD_DEPTH += 1
    if _HERMETIC_GUARD_DEPTH > 1:
        return
    httpx.HTTPTransport.handle_request = _hermetic_handle_request
    httpx.AsyncHTTPTransport.handle_async_request = _hermetic_handle_async_request
    if _httpx2 is not None:
        _httpx2.HTTPTransport.handle_request = _hermetic_handle_httpx2_request
        _httpx2.AsyncHTTPTransport.handle_async_request = (
            _hermetic_handle_httpx2_async_request)
    if _RequestsHTTPAdapter is not None:
        _RequestsHTTPAdapter.send = _hermetic_requests_send
    urllib.request.OpenerDirector.open = _hermetic_opener_open


def pytest_configure(config):
    _install_hermetic_egress_guard()


def pytest_unconfigure(config):
    global _HERMETIC_GUARD_DEPTH
    if _HERMETIC_GUARD_DEPTH == 0:
        return
    _HERMETIC_GUARD_DEPTH -= 1
    if _HERMETIC_GUARD_DEPTH:
        return
    httpx.HTTPTransport.handle_request = _ORIGINAL_SYNC_HANDLE_REQUEST
    httpx.AsyncHTTPTransport.handle_async_request = (
        _ORIGINAL_ASYNC_HANDLE_ASYNC_REQUEST)
    if _httpx2 is not None:
        _httpx2.HTTPTransport.handle_request = (
            _ORIGINAL_HTTPX2_SYNC_HANDLE_REQUEST)
        _httpx2.AsyncHTTPTransport.handle_async_request = (
            _ORIGINAL_HTTPX2_ASYNC_HANDLE_ASYNC_REQUEST)
    if _RequestsHTTPAdapter is not None:
        _RequestsHTTPAdapter.send = _ORIGINAL_REQUESTS_ADAPTER_SEND
    urllib.request.OpenerDirector.open = _ORIGINAL_OPENER_OPEN


@pytest.fixture(scope="session", autouse=True)
def _hermetic_egress_guard():
    """#4387 item 2: the process-wide transport guard's recorder.

    Session-scoped and autouse so a test — or a module-scoped `client` fixture
    whose TestClient boot fires the JWKS pre-warm — has the recorder in place.
    The INSTALL itself happens in `pytest_configure`, so collection is covered
    too (see above); this fixture is the stable name for it.
    """
    yield _HERMETIC_EGRESS


@pytest.fixture(autouse=True)
def _hermetic_egress_live_bypass(request):
    """Let @pytest.mark.live / @pytest.mark.integration reach the real net.

    Those tests are excluded from the deterministic suite and reach real
    upstreams by design (the #1787 probes, the Resend integration test).

    `allow_live` is a process global, so the guarantee is "blocked unless a
    live item is in flight", NOT "blocked by policy for all non-live work":
    egress from a straggling worker (#4608) during a live test is delegated to
    the real transport. Keying the decision on the requesting thread/context
    would tighten it; that is a separate change, not this one (#4387 review).
    """
    previous = _HERMETIC_EGRESS.allow_live
    live_item = any(
        request.node.get_closest_marker(marker)
        for marker in _HERMETIC_NETWORK_MARKERS)
    _HERMETIC_EGRESS.allow_live = live_item
    # A live/integration item reaches the real network by design, so the
    # suite's offline embedder default must not hold for it. huggingface_hub
    # latches its flag at import; flip the loaded constants module too because
    # is_offline_mode() reads the module attribute at call time.
    offline_prev = (os.environ.get("HF_HUB_OFFLINE"),
                    os.environ.get("TRANSFORMERS_OFFLINE"))
    hf_constants = sys.modules.get("huggingface_hub.constants")
    hf_offline_prev = (getattr(hf_constants, "HF_HUB_OFFLINE", None)
                       if hf_constants is not None else None)
    if live_item:
        os.environ["HF_HUB_OFFLINE"] = "0"
        os.environ["TRANSFORMERS_OFFLINE"] = "0"
        if hf_constants is not None:
            hf_constants.HF_HUB_OFFLINE = False
    try:
        yield
    finally:
        _HERMETIC_EGRESS.allow_live = previous
        for name, value in (("HF_HUB_OFFLINE", offline_prev[0]),
                            ("TRANSFORMERS_OFFLINE", offline_prev[1])):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        if live_item:
            # Re-resolve: a live item can import huggingface_hub for the first
            # time, latching HF_HUB_OFFLINE=False under the bypass env. Restore
            # the pre-fixture latch, or the library's own truthiness of the
            # restored env pair when the module did not exist before.
            hf_constants = sys.modules.get("huggingface_hub.constants")
            if hf_constants is not None:
                if hf_offline_prev is not None:
                    hf_constants.HF_HUB_OFFLINE = hf_offline_prev
                else:
                    hf_constants.HF_HUB_OFFLINE = _hf_offline_env_is_true()


@pytest.fixture
def hermetic_egress():
    """The recorded #4387 egress interactions, cleared for this test.

    Exposed so a test can assert what the analytics sink actually POSTed (or
    that a JWKS fetch was answered) now that the transport — not the
    individual test — owns the stub. The payload-asserting tests that install
    their own `httpx.Client` stub keep observing their own recorder; they do
    not need this one.

    The recorder is OPT-IN: `recording` defaults to False, so tests that do not
    ask for this fixture do not accumulate calls into it (#4387 review).
    """
    _HERMETIC_EGRESS.clear()
    _HERMETIC_EGRESS.recording = True
    try:
        yield _HERMETIC_EGRESS
    finally:
        _HERMETIC_EGRESS.recording = False


# ── #3820 (cycle-2 P1): the analytics-alert channel is OFF for every test ───
# The write path now has a terminal outcome, and three of its four exits can
# reach the alert leg (`dropped` at once, `fallback` once the streak crosses
# `_ANALYTICS_FALLBACK_ALERT_AFTER`, and the resolve on a recovered write).
# Unpatched, that leg builds the REAL `AlertStore` from whatever the process
# env carries: on a machine holding production secrets (an ambient
# `DR_ISSUES_PAT` + `R2_*`, or `SUPABASE_SERVICE_ROLE_KEY` with `SUPABASE_URL`
# deleted — which the P1-2 arm classifies as `fallback`) a suite run PUTs to
# prod R2, searches and can CREATE a real `[DR] ANALYTICS_SINK_DEGRADED` GitHub
# issue, and pushes Telegram. The per-file guard this replaces covered only
# `tests/test_analytics_write_path_resolution.py`; this one covers EVERY test.
# `_ANALYTICS_DEGRADED_STREAK` / `_ANALYTICS_RESOLVE_PENDING` /
# `_ANALYTICS_RESOLVE_NOT_BEFORE` are
# process globals with no other reset, the outcome counter is a process-global
# Prometheus `Counter`, and `_ANALYTICS_COUNTS` is the in-process dict the
# incident detail reads — all are reset per test.
#
# The LOCAL JSONL SINK is the fifth write path and is isolated here too: with
# `_ANALYTICS_FALLBACK_PATH` left as the module default (`None`) the writer
# resolves `~/.tortoise/analytics_fallback.jsonl` — the REAL file, and on the
# production box the DR runbook's recovery source (`docs/ops/registry-backup-dr.md`).
# Only four test files ever set the path, so every other emit path appended
# test-fixture ids to the real file. Redirecting it to `tmp_path` closes that
# suite-wide.
_REAL_ANALYTICS_ALERT_STORE = None
# The production module-level ``_ANALYTICS_COUNTS`` object, captured before the
# isolation replaces the attribute. The replacement is a fresh derivation each
# test, which is right for isolation but HIDES whether the real dict is itself
# derived — a test pinning that derivation must read this captured object.
_REAL_ANALYTICS_COUNTS = None


@pytest.fixture(autouse=True)
def _analytics_alert_isolation(monkeypatch, tmp_path):
    """Never let a test build a real analytics sink incident (#3820 P1).

    Patches the documented indirection seam ``_analytics_alert_store`` to a
    no-op and clears the episode latch, the degraded streak, the outcome
    counter and the in-process outcome counts. The local JSONL sink is
    redirected into the test's ``tmp_path`` as well, so no test can append to
    the REAL ``~/.tortoise/analytics_fallback.jsonl``. Tests that mean to
    exercise the store install their own fake via ``monkeypatch.setattr`` in
    the test body (that runs later, so it wins); the few that pin the REAL
    construction leg opt back in with the ``real_analytics_alert_store``
    fixture.
    """
    global _REAL_ANALYTICS_ALERT_STORE, _REAL_ANALYTICS_COUNTS
    import tortoise.hosted_api as ha
    import tortoise.monitoring as mon

    if _REAL_ANALYTICS_ALERT_STORE is None:
        _REAL_ANALYTICS_ALERT_STORE = ha._analytics_alert_store
    monkeypatch.setattr(ha, "_analytics_alert_store", lambda: None)
    monkeypatch.setattr(ha, "_ANALYTICS_DEGRADED_STREAK", 0)
    # `PENDING=True, NOT_BEFORE=None` is the process-start state: an incident
    # may have been left open by a dead process, so the first delivered write
    # probes (the CLEAN state omits the probe).
    monkeypatch.setattr(ha, "_ANALYTICS_RESOLVE_PENDING", True)
    monkeypatch.setattr(ha, "_ANALYTICS_RESOLVE_NOT_BEFORE", None)
    # #3820 cycle-9 P2-2: the resolve's in-flight claim. A leaked ``True`` from
    # one test would make every later test's resolve SKIP, so the suite-wide
    # isolation resets it with the rest of the resolve state.
    monkeypatch.setattr(ha, "_ANALYTICS_RESOLVE_INFLIGHT", False)
    if _REAL_ANALYTICS_COUNTS is None:
        _REAL_ANALYTICS_COUNTS = ha._ANALYTICS_COUNTS
    monkeypatch.setattr(ha, "_ANALYTICS_COUNTS",
                        {o: 0 for o in ha._ANALYTICS_OUTCOMES})
    monkeypatch.setattr(ha, "_ANALYTICS_FALLBACK_PATH",
                        str(tmp_path / "analytics_fallback.jsonl"))
    # #4462: the pooled analytics HTTP client is a process-wide cache. A client
    # built under one test's monkeypatched ``httpx.Client`` (or env) must not
    # serve the next test — several tests read the client CONSTRUCTED during
    # their own run (``instances[0].init_kwargs`` in
    # ``test_analytics_write_path_resolution``). Swapping the cache dict by
    # reference makes each test start with an empty cache; monkeypatch restores
    # the untouched original at teardown.
    #
    # Neither client is closed here on purpose. The swap leaves each
    # unreferenced once monkeypatch restores the attribute at teardown, so GC
    # reclaims them; calling ``_analytics_http_reset()`` instead would close a
    # client while a straggling telemetry worker (``_cp_offload`` abandons the
    # AWAIT on a wait-bound miss but never the daemon worker, CPython #87185)
    # may still be mid-POST — the #4608 class, which turns a delivered event
    # into a spurious ``fallback``. A test that builds a REAL client AND emits
    # closes it in its own ``finally`` (``test_pooled_client_reuses_one_tcp_
    # connection_across_emits``).
    monkeypatch.setattr(ha, "_ANALYTICS_HTTP_CACHE",
                        {"key": None, "client": None})
    # #3944: the heartbeat and the canary counter are process globals too. The
    # heartbeat must not leak a delivered timestamp into a later absence test
    # (it would read FRESH), and the counter must not accumulate across the
    # suite. The canary TASK itself is armed at TestClient lifespan entry and
    # sleeps first, so with the production 300 s period it never emits during a
    # test; tests that mean to exercise it patch the period themselves.
    monkeypatch.setattr(ha, "_ANALYTICS_LAST_DELIVERED_AT", None)
    monkeypatch.setattr(ha, "_ANALYTICS_CANARY_ATTEMPTS", 0)
    mon.ANALYTICS_OUTCOME_COUNT.clear()


@pytest.fixture
def real_analytics_alert_store(monkeypatch, _analytics_alert_isolation):
    """Opt out of ``_analytics_alert_isolation`` for the REAL store leg.

    Only for tests that pin what the real builder does (T14/T15 in
    ``tests/test_analytics_fallback_alert.py``). Those replace the object store
    (``_backup_storage`` -> ``MemoryStorage``) and both egress endpoints, so
    restoring the real builder cannot reach R2, GitHub or Telegram.

    This fixture does NOT itself patch the object store or the egress
    callables — a requester that restores the real builder without them can
    reach real infrastructure. Every requester must install both (as T14 and
    T15 do).
    """
    import tortoise.hosted_api as ha

    real = _REAL_ANALYTICS_ALERT_STORE
    assert real is not None, "real builder not captured — check fixture order"
    monkeypatch.setattr(ha, "_analytics_alert_store", real)
    return real


@pytest.fixture
def real_analytics_counts(_analytics_alert_isolation):
    """The production module-level ``_ANALYTICS_COUNTS`` object.

    ``_analytics_alert_isolation`` REPLACES the module attribute with a fresh
    derivation each test. That is right for isolation, but it masks whether the
    REAL module-level dict is itself derived: a test pinning the derivation
    must read this captured object instead of the replacement.
    """
    assert _REAL_ANALYTICS_COUNTS is not None, (
        "real counts not captured — check fixture order")
    return _REAL_ANALYTICS_COUNTS


_REAL_OPERATOR_ALERT_STORE = None
#: The captured REAL ``operator_alert.billing_email_config`` (#16025). The email leg
#: of ``alert_provider_billing_exhausted`` reads the Resend credential through this
#: seam on the CALLER's thread, so it must be isolated independently of the store:
#: a test that restores the real alert store must still never reach Resend.
_REAL_BILLING_EMAIL_CONFIG = None


@pytest.fixture(autouse=True)
def _operator_alert_isolation(monkeypatch):
    """Never let a test build a real #3981 operator incident OR send its email.

    Patches the operator plane's OWN seams (``operator_alert.alert_store`` and,
    since #16025, ``operator_alert.billing_email_config``) so it
    is isolated INDEPENDENTLY of ``_analytics_alert_isolation`` — notably, a test
    that restores the real analytics builder (``real_analytics_alert_store``)
    must not thereby un-isolate this plane. Resets the throttle/latch/bound and
    asserts the pool drained, so a worker cannot run after the test (and cannot
    write state into the next test). A test that needs the REAL builder requests
    ``real_operator_alert_store`` — a test that calls it under the autouse patch
    would silently get ``None`` and could never satisfy its own assertion.

    ``billing_email_config`` is patched to ``lambda: None`` for the same reason
    one layer out: the billing-exhausted EMAIL leg deliberately fires even when
    ``alert_store()`` is ``None``, so isolating the store alone would leave every
    test that touches a 402/key-limit path able to POST to Resend. A test that
    wants the leg requests ``real_billing_email_config``.
    """
    global _REAL_OPERATOR_ALERT_STORE, _REAL_BILLING_EMAIL_CONFIG
    import tortoise.operator_alert as oa
    from tortoise import alert_channel

    if _REAL_OPERATOR_ALERT_STORE is None:
        _REAL_OPERATOR_ALERT_STORE = oa.alert_store
    if _REAL_BILLING_EMAIL_CONFIG is None:
        _REAL_BILLING_EMAIL_CONFIG = oa.billing_email_config
    monkeypatch.setattr(oa, "alert_store", lambda: None)
    monkeypatch.setattr(oa, "billing_email_config", lambda: None)
    oa.reset_operator_alert_state_for_tests()
    # The Resend budget counters are PROCESS-wide module state: an email leg that
    # reserved a slot in one test would shrink the allowance the next test sees,
    # which reads as a mysterious budget-exhaustion failure rather than as
    # leakage. Reset only when the module is already loaded — this fixture must
    # not import it for every test (it pulls httpx and the whole notify chain).
    _en = sys.modules.get("tortoise.email_notify")
    if _en is not None:
        _en._send_counts_day = 0
        _en._send_counts_month = 0
        _en._send_counts_day_period = ""
        _en._send_counts_month_period = ""
    # The light leg's MemoryStorage is a PROCESS-wide singleton: a title filed
    # by one test stays "already filed" for the next, which is a latent DEDUP
    # collision rather than anything a test asked for. Reset it per test — and
    # the HOSTED leg's own singleton too: under TORTOISE_BACKUP_STORAGE=memory
    # `hosted_api._backup_storage` returns it, so the same collision is reachable
    # through the hosted builder (e.g. a cap-firing test), and resetting only one
    # leg leaves the suite order-dependent. Only touched when that module is
    # already loaded — this fixture must not import the hosted app for every test.
    alert_channel.reset_memory_storage_for_tests()
    _ha = sys.modules.get("tortoise.hosted_api")
    if _ha is not None:
        _ha._MEMORY_BACKUP_STORE = None
    yield
    # Honest limit: a handle aged past _INFLIGHT_STALE_S is dropped from _HANDLES,
    # so a genuinely wedged worker is untracked here and this join cannot speak for
    # it (its reservation is deliberately still held). This asserts the normal
    # case — nothing an individual test dispatched is still running when it ends.
    assert oa.join_operator_alerts(timeout=5.0) == 0, (
        "operator-alert pool did not drain")


@pytest.fixture(autouse=True)
def _skos_backfill_isolation(monkeypatch):
    """Never let a test spawn the process-lifetime ``skos_backfill`` worker
    by default (#16892).

    ``record_writer._schedule_skos_relation_backfill`` submits a background
    ``_default_connect`` + chunked backfill when a live write commits core SKOS
    vocabulary. Unrelated tests whose connection doubles look like real drivers
    (e.g. ``FakeStatusConnection`` carries ``.info``) would therefore run
    background SQL mid-test and leak work across teardown. Stub the scheduler
    to a clean no-op, reset the in-process coalescing state on both sides, and
    drain any worker a test deliberately initialized before tearing its seams
    down. Resolved through ``sys.modules`` so an un-imported record_writer costs
    nothing; a test that needs the real scheduler restores it explicitly.
    """
    rw_setup = sys.modules.get("tortoise.record_writer")
    if rw_setup is not None:
        reset = getattr(rw_setup, "_reset_skos_backfill_state", None)
        if callable(reset):
            reset()
        if hasattr(rw_setup, "_schedule_skos_relation_backfill"):
            monkeypatch.setattr(
                rw_setup, "_schedule_skos_relation_backfill", lambda **kwargs: False,
            )
    yield
    rw_now = sys.modules.get("tortoise.record_writer")
    rw = (
        rw_now
        if (
            rw_now is not None
            and callable(getattr(rw_now, "_reset_skos_backfill_state", None))
        )
        else rw_setup
    )
    if rw is None:
        return
    worker_name = getattr(rw, "SKOS_BACKFILL_WORKER_NAME", None)
    monitoring = sys.modules.get("tortoise.monitoring")
    if monitoring is not None and worker_name is not None:
        worker = getattr(monitoring, "_DAEMON_WORKERS", {}).get(worker_name)
        if worker is not None:
            worker.drain(timeout=5.0)
    reset = getattr(rw, "_reset_skos_backfill_state", None)
    if callable(reset):
        reset()


@pytest.fixture(autouse=True)
def _abuse_alert_delivery_isolation():
    """Clear the abuse notification delivery ledger between tests (#14407).

    ``notify._delivery`` is a PROCESS-wide bound: one message per
    ``(kind, subject)`` per window (24h for an incident class, 6h for an
    activity digest). Left shared, the first test to notify ``abuse_flag`` for
    ``t1`` would silently swallow an unrelated test's expected message — a
    latent cross-test collision rather than anything a test asked for, exactly
    the hazard the #3968 ``MemoryStorage`` singleton taught on the storage side.

    No test asserts the pre-bound behaviour by ACCIDENT: a test that means to
    pin the bound resets the ledger itself and drives its own clock (see
    ``tests/test_14407_alert_delivery.py``).
    """
    import tortoise.notify as notify

    notify.reset_abuse_delivery_for_tests()
    yield
    notify.reset_abuse_delivery_for_tests()


@pytest.fixture
def real_operator_alert_store(monkeypatch, _operator_alert_isolation):
    """OPT OUT of ``_operator_alert_isolation`` for the builder-under-test.

    Restores the captured REAL ``operator_alert.alert_store``. As with
    ``real_analytics_alert_store``, this does NOT itself patch the object store
    or the egress callables: a requester that restores the real builder without
    them can reach real infrastructure, so every requester must install both.
    """
    import tortoise.operator_alert as oa

    assert _REAL_OPERATOR_ALERT_STORE is not None, (
        "real builder not captured — _operator_alert_isolation must run first"
    )
    monkeypatch.setattr(oa, "alert_store", _REAL_OPERATOR_ALERT_STORE)
    return _REAL_OPERATOR_ALERT_STORE


@pytest.fixture
def real_billing_email_config(monkeypatch, _operator_alert_isolation):
    """OPT OUT of the ``billing_email_config`` isolation for the leg under test.

    Restores the captured REAL resolver, so a test can drive
    ``alert_provider_billing_exhausted``'s email leg. It does NOT itself patch the
    EGRESS: the test must monkeypatch
    ``tortoise.provider_balance.send_resend_email`` — and a requester that restores
    this resolver without patching egress can reach real Resend, exactly as with
    ``real_operator_alert_store``.
    """
    import tortoise.operator_alert as oa

    assert _REAL_BILLING_EMAIL_CONFIG is not None, (
        "real billing_email_config not captured — _operator_alert_isolation must "
        "run first")
    monkeypatch.setattr(oa, "billing_email_config", _REAL_BILLING_EMAIL_CONFIG)
    return _REAL_BILLING_EMAIL_CONFIG


@pytest.fixture
def force_sparse_tfidf(monkeypatch):
    """#2573/#2772: pin the sparse TF-IDF fallback (no embedder) for the test.

    CI may run with the bge embedder cache present or absent (python-ci.yml
    treats a failed HF download as a WARN and lets the suite run
    TF-IDF-degraded), so any test pinning exact retrieval pool sizes must
    pin the embedder state or it is environment-dependent. Request this
    fixture in such a test; assertions are unchanged (this promotes
    #2573's inline ``_force_sparse_tfidf`` pattern from
    ``tests/eval/retrieval/test_oracle.py`` to a shared named home — older
    inline copies predate it; #2678 retired the eval arm's copy in favour
    of the ``force_sparse=True`` seam, so this fixture's remaining callers
    are the pin-exact-pool tests).
    """
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get", classmethod(
        lambda cls, load_timeout=None: None))
    return None


@pytest.fixture
def force_embedder_on(monkeypatch):
    """#3223: pin a DETERMINISTIC embedder-ON state for the test.

    ``force_sparse_tfidf`` (above) pins the embedder OFF. The SHIPPED
    configuration is the opposite one, and before #3223 there was no way to
    pin it on without depending on the ambient HF cache — which python-ci.yml
    treats as present-or-absent (a failed download is a WARN), the very
    non-determinism ``force_sparse_tfidf``'s note records. This is the
    counterpart: a deterministic stand-in embedder, monkeypatched at the SAME
    seam, so a test can exercise the hybrid (RRF FTS + vector) retrieval leg
    in EVERY lane — including a lane with no model cache, where it would
    otherwise block on a cold load and then degrade to sparse.

    The stand-in embeds by a stable per-text hash (not ``hash()``, which is
    salted per process), so a text's vector is reproducible across runs and
    unrelated texts land at comparable distance from a query — i.e. the vector
    half returns its nearest Objects for ANY term, exactly the shipped
    behaviour #3223 records. It returns the store's own width
    (``EMBEDDING_DIM``) so a docker ``vecf32``/HNSW write path accepts it.

    Assertions must never depend on the vectors' VALUES, only on the leg
    being live; a test that needs a specific semantic ranking must build its
    own embedder.
    """
    import hashlib

    import numpy as np

    from tortoise.embeddings import EMBEDDING_DIM, EmbeddingModel

    class _DeterministicEmbedder:
        """Stable 384-dim embedder — no model, no network, no cache."""

        def encode(self, texts, batch_size=32, show_progress_bar=False):
            rows = []
            for text in texts:
                seed = int.from_bytes(hashlib.sha256(
                    str(text).encode("utf-8")).digest()[:8], "big")
                vec = np.random.default_rng(seed).standard_normal(EMBEDDING_DIM)
                norm = float(np.linalg.norm(vec))
                rows.append(vec / norm if norm else vec)
            return np.stack(rows).astype(np.float32)

    monkeypatch.setattr(EmbeddingModel, "get", classmethod(
        lambda cls, load_timeout=None: _DeterministicEmbedder()))
    return None


# ── #7655: keep pytest-timeout's per-test guard from being disarmed ────────
# pytest-timeout's default `signal` method shares `ITIMER_REAL` with the code
# under test, so an in-process `signal.alarm()` silently replaces the per-test
# timeout (measured: a `sleep(60)` after `signal.alarm(600)` ran to a 15 s
# outer bound instead of failing at `--timeout=3`). The autouse fixture below
# refuses that takeover while the harness owns the timer, and
# `tests._signal_hygiene.harness_safe_sigalrm` is the sanctioned way for a test
# to use SIGALRM. Mechanism + regression pins: `tests/test_timeout_not_disarmable.py`.
from tests._signal_hygiene import harness_sigalrm_integrity  # noqa: E402, F401

# ── #4069: per-test temp-directory teardown ────────────────────────────────
# `$TMPDIR` churned to 362,962 entries with nothing older than three days:
# the suite's `tempfile.mkdtemp(prefix=...)` call sites create a directory
# per invocation and never remove it, and that tree is the one the reaper's
# socket census walks (~41% CPU per call at 224k depth-2 entries). The fix
# is structural — re-exported here so the autouse fixture applies suite-wide,
# tracking every `mkdtemp` a test creates and removing it at teardown. The
# mechanism and its safety properties live in `tests/_tmpdir_hygiene.py`;
# the operator-invoked backlog sweep is `tools/tmpdir_sweep.py`.
from tests._tmpdir_hygiene import track_tempfile_artifacts  # noqa: E402, F401

# ── #9208: per-test isolation of the change feed's PROCESS-GLOBAL state ────
# `event_store._DEGRADED` is process memory keyed by (store identity, graph),
# and a refused `:GraphEvent` write latches it until an explicit
# `clear_degraded()`. A latch that outlives its test refuses every later
# `poll_events` for that graph IN THE PROCESS, and `shared_embedded_db` is ONE
# session-stable path shared by several files — so the first armed-door/refusal
# test on it would refuse every later poll in the session (#9208 review).
#
# Two halves, and the ORDER is the whole point (#9208 review, P1):
#
#   * BEFORE the test — CLEAR SILENTLY. That is the isolation: each case starts
#     from "healthy" whatever ran earlier, so a suite that never degrades
#     anything cannot be reddened by this fixture.
#   * AFTER the test — if state is still latched, CLEAR AND FAIL, naming the node
#     that LEFT it. Attribution has to live in the after half and not in a
#     pre-test check: this fixture's own post-test clear runs first, so a
#     pre-test check could never see a leak made by the previous test — the
#     polluter the old message claimed it named. It could only ever fire for a
#     session/module-scoped fixture's setup or for state recorded after a test's
#     own finalizers (#9208 review).
#
# The check is EMPTINESS, not key identity: a driver's per-construction identity
# keeps two concurrent tests from colliding, it does NOT make a leftover
# invisible. `tests/test_event_store.py`'s #5379 allocator ceiling really does
# latch one — a refused emit IS a loss — and clears it in a `finally` for this
# reason; a future test that forgets is named here instead of reddening the next
# one. The decision lives in `tests/_change_feed_isolation.py` so a test can pin
# it (it used to be unreachable code inside this fixture).
#
# Imported lazily and defensively — BOTH imports, inside the one `try`: this
# must never be the reason a suite that does not touch the event store fails to
# run. (A helper import left outside the `try` would error EVERY test at setup
# on a typo in `tests/_change_feed_isolation.py`, which is precisely the failure
# mode this guard exists to prevent.)
#
# ⛔ WHY `event_store._DEGRADED` IS **NOT** IN `tests/_verdict.py::PROCESS_GLOBALS`
# (#9208 review). Rule 4 of the harness says a per-test process-global reset
# belongs in that registry "not as a second per-module fixture", and the
# ordering would even allow it (this fixture is defined after
# `_process_global_isolation`, so it tears down FIRST and still samples before
# the registry's own reset). The reason it cannot carry this one is `_verdict`'s
# reset is IMPORT-FORCING: `reset_process_globals` does
# `importlib.import_module("tortoise.event_store")` for every declared dotted
# name, twice per test, in EVERY suite — including the suites that never touch
# the event store, which is exactly what the defensive import above exists to
# avoid (`_reset_hosted_registry_probe` uses a lazy `sys.modules.get` for the
# same reason). And the attribution half is not expressible there at all:
# `reset_process_globals` SETS an attribute, it cannot sample-then-`pytest.fail`
# with the polluter's nodeid. So: the registry keeps its one entry, the sample
# stays here, and `tests/_verdict.py` carries the cross-reference so the pinned
# set is not misread as complete.


@pytest.fixture(autouse=True)
def _change_feed_state_isolation(request):
    try:
        from tests._change_feed_isolation import leaked_state_message
        from tortoise import event_store as _event_store
    except Exception:  # pragma: no cover — importable everywhere in this suite
        yield
        return

    # Isolation: a clean start, silently, whatever earlier setup left behind.
    _event_store.clear_degraded()
    try:
        yield
    finally:
        # Attribution, and CLEAR BEFORE FAILING: a teardown failure must not
        # cascade the same red through every remaining test in the shard.
        leftover = _event_store.degraded_graphs()
        _event_store.clear_degraded()
        message = leaked_state_message(leftover, request.node.nodeid)
        if message is not None:
            pytest.fail(message)


# MCP v2 clean break (#17543): retire pre-v2 flat-surface contract modules at
# item level (module-level skips are refused by the live-storage collection gate).
_V2_RETIRED_TEST_MODULES = {
    "test_consumed_sdk_binding_3904": "MCP v2 clean break (#17543): superseded by tests/test_mcp_v2_surface.py",
    "test_11609_door_retirement": "MCP v2 clean break (#17543): pre-v2 container/forwarding contract retired",
    "test_surface_resolution": "MCP v2 clean break (#17543): pre-v2 flat registry resolution retired",
    "test_bridge_table": "MCP v2 clean break (#17543): Phase-0 #4282 bridge table retired",
    "test_mcp_rename_table": "MCP v2 clean break (#17543): Phase-0 #4282 rename table retired",
    "test_sdk_rename_table": "MCP v2 clean break (#17543): Phase-0 #4282 SDK rename table retired",
    "test_17317_asymmetric_enforcement": "MCP v2 clean break (#17543): pre-v2 flat-surface MCP calls retired",
    "test_9664_premise_census": "MCP v2 clean break (#17543): pre-v2 health-tool census retired",
    "test_capstone_12186_recall": "MCP v2 clean break (#17543): pre-v2 registry lookup retired",
    "test_16666_w1b1_decisions_urls_work": "MCP v2 clean break (#17543): pre-v2 29-tool MCP list retired",
    "test_audit": "MCP v2 clean break (#17543): pre-v2 graph_overview container registry retired",
    "test_change_feed_2353": "MCP v2 clean break (#17543): pre-v2 response_fields row retired",
    "test_w4_why_enrichment": "MCP v2 clean break (#17543): pre-v2 flat response shape retired",
    "test_9664_capstone_connector_to_record": "MCP v2 clean break (#17543): pre-v2 journey tools retired",
    "test_source_inheritance_own": "MCP v2 clean break (#17543): pre-v2 source tool surface retired",
    "test_15761_ingest_knowledge": "MCP v2 clean break (#17543): pre-v2 flat ingest tool retired",
    "test_16915_bulk_ops": "MCP v2 clean break (#17543): pre-v2 flat delete tool check retired",
    "test_9340_graph_tool_argument": "MCP v2 clean break (#17543): pre-v2 graph-arg registry assumptions retired",
    "test_10084_graph_disclosure": "MCP v2 clean break (#17543): pre-v2 write-set/refusal disclosure cases retired",
    "test_ingest_audit": "MCP v2 clean break (#17543): pre-v2 registry row retired",
}


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items):
    for item in items:
        mod = getattr(item, "module", None)
        stem = mod.__name__.rsplit(".", 1)[-1] if mod is not None else ""
        if stem in _V2_RETIRED_TEST_MODULES:
            item.add_marker(pytest.mark.skip(reason=_V2_RETIRED_TEST_MODULES[stem]))
