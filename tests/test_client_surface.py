"""Client re-export surface + end-to-end wheel acceptance gate (#526, PR #1313).

(a) The `tortoise_client` shim must re-export exactly the canonical driver
    API from `tortoise.mcp_client` (available, call_tool, get_client,
    list_tools, status) — the client-first import surface. The re-exported
    names must BE the mcp_client objects (identity), not copies.
(b) The fixed `client/verify_client.sh` acceptance gate must PASS against a
    freshly built wheel, run from a NEUTRAL CWD (the repo tree must never
    shadow the installed wheel). Network + slow — marked `slow` (excluded
    from the fast suite) and skipped when a wheel build isn't feasible.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CLIENT_DIR = REPO_ROOT / "client"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"

REEXPORTS = ("available", "call_tool", "get_client", "list_tools", "status")
ENGINE_ONLY_SYMBOLS = ("sdk", "projection", "ep", "FalkorDB")


def test_client_shim_reexports_match_mcp_client():
    """The shim re-exports the canonical driver defs — same objects, not copies."""
    import tortoise.mcp_client as mcp

    # Import the shim from client/ AFTER the engine package is cached, so
    # its `from tortoise.mcp_client import ...` binds the canonical driver.
    sys.path.insert(0, str(CLIENT_DIR))
    try:
        import tortoise_client as tc
    finally:
        sys.path.remove(str(CLIENT_DIR))

    assert str(Path(tc.__file__).resolve()).startswith(str(CLIENT_DIR.resolve()))
    assert "__version__" in tc.__all__  # explicit surface declaration
    for name in REEXPORTS:
        assert name in tc.__all__, f"{name} missing from tortoise_client.__all__"
        assert hasattr(tc, name), f"{name} missing from tortoise_client"
        assert getattr(tc, name) is getattr(mcp, name), (
            f"tortoise_client.{name} is not tortoise.mcp_client.{name}"
        )
    # Engine surface must NOT leak into the client-first namespace.
    for engine_only in ENGINE_ONLY_SYMBOLS:
        assert not hasattr(tc, engine_only), (
            f"engine symbol {engine_only} leaked into tortoise_client"
        )


@pytest.mark.slow
def test_verify_client_wheel_gate():
    """Build a fresh wheel and run client/verify_client.sh from a neutral CWD.

    The gate must pass for the RIGHT reasons: import checks resolve the
    installed wheel (neutral CWD + `python -I` + venv __file__ assertion),
    and the wheel-content whitelist rejects anything outside the client
    module set. Skipped when a wheel build isn't feasible in this env.
    """
    if not shutil.which("bash"):
        pytest.skip("bash not available")
    if not shutil.which("python3.12"):
        pytest.skip("python3.12 not available")

    env = dict(os.environ)
    shim_dir = None
    if not _python3_build_usable():
        # build_client.sh resolves `python3` from PATH — shim it to 3.12 so
        # the canonical build path is exercised on hosts whose default
        # python3 is missing/old/pip-less (e.g. uv venvs), and skip early
        # when even 3.12 is unusable.
        shim_dir = Path(tempfile.mkdtemp(prefix="tw-pyshim-"))
        (shim_dir / "python3").symlink_to(shutil.which("python3.12"))
        env["PATH"] = f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"

    out_dir = Path(tempfile.mkdtemp(prefix="tw-client-wheel-"))
    neutral = Path(tempfile.mkdtemp(prefix="tw-neutral-"))
    try:
        # Canonical build (client/build_client.sh stages the shared modules).
        res = subprocess.run(
            ["bash", str(CLIENT_DIR / "build_client.sh"), str(out_dir)],
            capture_output=True, text=True, timeout=600, env=env,
        )
        wheels = sorted(out_dir.glob("*.whl"))
        if res.returncode != 0 or not wheels:
            pytest.skip(f"wheel build not feasible in this env: {res.stderr[-500:]}")

        res = subprocess.run(
            ["bash", str(CLIENT_DIR / "verify_client.sh"), str(wheels[0])],
            capture_output=True, text=True, timeout=900,
            cwd=str(neutral),
        )
        assert res.returncode == 0, (
            f"verify_client.sh FAILED against {wheels[0].name}:\n"
            f"--- stdout ---\n{res.stdout}\n--- stderr ---\n{res.stderr}"
        )
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
        shutil.rmtree(neutral, ignore_errors=True)
        if shim_dir is not None:
            shutil.rmtree(shim_dir, ignore_errors=True)


def _python3_build_usable() -> bool:
    """True when the `python3` on PATH can build the client (>=3.12 + pip)."""
    exe = shutil.which("python3")
    if not exe:
        return False
    try:
        r = subprocess.run(
            [exe, "-c", "import sys; print(f'{sys.version_info.major} {sys.version_info.minor}')"],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode != 0:
            return False
        major, minor = (int(x) for x in r.stdout.split())
        if (major, minor) < (3, 12):
            return False
        r = subprocess.run(
            [exe, "-m", "pip", "--version"], capture_output=True, text=True, timeout=60,
        )
        return r.returncode == 0
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


# --- wheel shared-module enumeration drift pins (#3805 / PR #4044 review) ----
#
# The client wheel's shared-module set has ONE source of truth: the
# `cp "$REPO_ROOT/tortoise/<mod>.py"` lines in client/build_client.sh — the
# copies that literally ship. client/shared_modules.sh derives the set from
# them for its consumers (the ci.yml `client` path gate, the ci.yml wheel
# whitelist, verify_client.sh Gate 0).
#
# Before PR #4044 the path gate carried its own literal list of three modules.
# Staging tortoise/status_vocabulary.py into the wheel therefore left the
# gate computing `client=false`, SILENTLY skipping client-build for the very
# module both client surfaces import — and client-build's acceptance gate is
# the only thing proving the thin-client boundary holds. These tests pin the
# derivation so a literal list cannot re-grow.

_BUILD_CP = re.compile(r'^cp\s+"\$REPO_ROOT/tortoise/([A-Za-z0-9_]+\.py)"', re.M)
_GATE_START = "cat > /tmp/ci-gates.py <<'PY'\n"
_WHITELIST_START = "      - name: Wheel content check — whitelist (thin driver only)\n"
_WHITELIST_END = "      - name: Acceptance gate (clean venv, client only)"


def _staged_shared_modules() -> list[str]:
    """The canonical modules client/build_client.sh copies into the wheel."""
    script = (CLIENT_DIR / "build_client.sh").read_text(encoding="utf-8")
    found = sorted(set(_BUILD_CP.findall(script)))
    assert found, "no `cp \"$REPO_ROOT/tortoise/*.py\"` copies in client/build_client.sh"
    return found


def _derived_shared_modules() -> list[str]:
    """What client/shared_modules.sh — the single extractor — derives."""
    res = subprocess.run(
        ["bash", str(CLIENT_DIR / "shared_modules.sh")],
        capture_output=True, text=True, cwd=str(REPO_ROOT), timeout=60,
    )
    assert res.returncode == 0, f"client/shared_modules.sh failed: {res.stderr}"
    return res.stdout.split()


def _ci_gate_source() -> str:
    """The Python per-surface path gate embedded in ci.yml's `changes` job."""
    yml = CI_YML.read_text(encoding="utf-8")
    start = yml.index(_GATE_START) + len(_GATE_START)
    end = yml.index("\n          PY\n", start)
    return textwrap.dedent(yml[start:end])


def _run_ci_gate(changed: list[str]) -> dict[str, bool]:
    """Execute the extracted gate over a changed-file set; return its outputs."""
    with tempfile.TemporaryDirectory(prefix="tw-ci-gate-") as td:
        script = Path(td) / "ci-gates.py"
        script.write_text(_ci_gate_source(), encoding="utf-8")
        out = Path(td) / "out.txt"
        res = subprocess.run(
            [sys.executable, str(script), str(out)],
            input="\n".join(changed), capture_output=True, text=True,
            cwd=str(REPO_ROOT), timeout=120,
        )
        assert res.returncode == 0, f"ci path gate failed: {res.stdout}\n{res.stderr}"
        written = out.read_text(encoding="utf-8")
    return {
        k: v == "true"
        for k, v in (ln.strip().split("=", 1) for ln in written.splitlines() if "=" in ln)
    }


def _ci_client_gate_entry() -> str:
    """The `"client": any_file(...)` entry of the extracted path gate."""
    gate = _ci_gate_source()
    start = gate.index('"client": any_file(')
    end = gate.index("\n    ),\n", start)
    return gate[start:end]


def test_client_shared_modules_extractor_matches_build_script():
    """The extractor and the build script's copy list are the same set."""
    assert _derived_shared_modules() == _staged_shared_modules()


def test_shared_modules_extractor_fails_closed():
    """An underivable set exits non-zero — it must never print nothing.

    A silent empty set is how a "derived" gate could skip the client leg
    while looking like it had simply nothing to do.
    """
    with tempfile.TemporaryDirectory(prefix="tw-shared-") as td:
        tmp = Path(td)
        shutil.copy(CLIENT_DIR / "shared_modules.sh", tmp / "shared_modules.sh")
        cmd = ["bash", str(tmp / "shared_modules.sh")]

        # (a) no build script at all
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert res.returncode != 0 and not res.stdout.strip()
        assert "not found" in res.stderr

        # (b) a build script whose copies are client SHIMS, not canonical modules
        (tmp / "build_client.sh").write_text(
            'cp "$SCRIPT_DIR/tortoise/__init__.py" "$STAGE/tortoise/__init__.py"\n',
            encoding="utf-8",
        )
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert res.returncode != 0 and not res.stdout.strip()
        assert "no canonical shared-module copies" in res.stderr


@pytest.mark.parametrize("module", _staged_shared_modules())
def test_client_gate_fires_for_every_staged_module(module: str):
    """PR #4044 review: touching ONE staged module alone must run client-build.

    RED before the fix for `status_vocabulary.py`: the gate's literal list
    named only mcp_client/config/exceptions, so the single-file diff computed
    `client=false` and the wheel build + verify_client.sh acceptance gate were
    skipped for a module the wheel ships.
    """
    assert _run_ci_gate([f"tortoise/{module}"])["client"] is True, (
        f"tortoise/{module} is staged into the client wheel but does not trip "
        f"the `client` path gate — client-build would be silently skipped"
    )


def test_client_gate_ignores_a_non_staged_module():
    """Negative control — the gate is not trivially true for every path."""
    assert _run_ci_gate(["tortoise/sdk.py"])["client"] is False


def test_client_gate_and_allowlists_derive_their_module_set():
    """No client consumer may re-grow a hand-maintained literal list (PR #4044)."""
    gate = _ci_gate_source()
    entry = _ci_client_gate_entry()
    assert "client/shared_modules.sh" in gate, (
        "the ci.yml gate must derive the wheel's shared-module set "
        "(client/shared_modules.sh)"
    )
    assert "SHARED" in entry, (
        "the ci.yml `client` gate entry must use the derived SHARED set"
    )
    for module in _staged_shared_modules():
        assert f"tortoise/{module}" not in entry, (
            f"the ci.yml `client` gate hard-codes tortoise/{module} — derive the "
            f"set instead so a newly staged module cannot be missed"
        )

    yml = CI_YML.read_text(encoding="utf-8")
    whitelist = yml[
        yml.index(_WHITELIST_START):yml.index(_WHITELIST_END, yml.index(_WHITELIST_START))
    ]
    assert "client/shared_modules.sh" in whitelist, (
        "the ci.yml wheel whitelist must derive its module set"
    )
    for module in _staged_shared_modules():
        assert module not in whitelist, (
            f"the ci.yml wheel whitelist hard-codes {module} — derive it instead"
        )

    verify = (CLIENT_DIR / "verify_client.sh").read_text(encoding="utf-8")
    assert "shared_modules.sh" in verify, (
        "verify_client.sh Gate 0 must derive its allowlist"
    )
    for module in _staged_shared_modules():
        assert module not in verify, (
            f"verify_client.sh Gate 0 hard-codes {module} — derive the allowlist instead"
        )


# ⛔ THE PROTOCOL PIN'S LITERAL LIVES ONCE PER DIST — in the requirement line, where a
# dependency tool updates it (#15310). These files DESCRIBE the pin to a human or to
# another automation, so a literal restated here is a copy NO tool updates: the
# bump that moved the pin left FOUR stale prose copies, each stating a version a dist
# no longer pinned — `client/README.md`, `docs/client-server-split.md` §4,
# `docs/architecture/11609-STRUCTURAL-BLOCKERS.md`, and `tortoise/mcp_client.py:973`
# (`fastmcp-slim==3.4.6`) — plus a stale CITATION in `.github/dependabot.yml`, which
# pointed at a comment that no longer said what it quoted (that one this guard cannot
# see; it scans literals). `CHANGELOG.md` and `docs/plans/*` are deliberately NOT in
# the scan set — but NOT because they are all historical: a changelog entry legitimately
# NAMES versions ("bumped `fastmcp` from A to B"), which is a record of a change, not a
# restatement of the current pin, and scanning for a literal cannot tell the two apart.
# The exception that proves the rule is a `[Unreleased]` bullet asserting the CURRENT
# tree's pin as policy — one such sentence existed in `CHANGELOG.md`'s thin-client entry
# and was hand-corrected in this PR (#15310), because no scan covers it.
#
# `tortoise/mcp_client.py` is in the scan set because it was the REAL MISS: it is the
# module this guard's rationale is about, and it is the one file the first cut of this
# guard could not see, so its stale copy survived into this branch and had to be fixed
# by hand (`fc524ff`). A scan set that omits the highest-consequence home is the
# omission the guard exists to prevent.
_PIN_PROSE_HOMES = (
    ".github/dependabot.yml",
    "client/README.md",
    "docs/architecture/11609-STRUCTURAL-BLOCKERS.md",
    "docs/client-server-split.md",
    "tortoise/mcp_client.py",
)
_PIN_REQUIREMENT = "client/pyproject.toml"
# `fastmcp==X.Y.Z`, `fastmcp-slim==X.Y.Z`, `fastmcp-slim[client]==X.Y.Z`. The `==` is
# what makes a match a RESTATEMENT OF THE PIN rather than prose naming a version
# ("fastmcp 3.x", which these same docs legitimately use for a measurement).
_PIN_LITERAL = re.compile(r"fastmcp(?:-slim)?(?:\[client\])?==\d+\.\d+\.\d+")


def test_the_protocol_pin_literal_is_declared_once_and_never_restated_in_prose():
    """A prose copy of the pin is a copy no dependency tool updates (#15310).

    RED before this change at FOUR prose homes — the requirement line is the only
    place the literal may appear, and each of these carried a `fastmcp…==X.Y.Z`
    literal that no dependency tool would ever have updated (measured with this
    guard's own `_PIN_LITERAL` against the base, `origin/main`). **Two of the four
    were already false at base; two were true at base and go stale on the next bump:**

    * `docs/architecture/11609-STRUCTURAL-BLOCKERS.md:109` — **already stale**: it
      cited the engine's pin as `fastmcp==3.4.10` while base's root `pyproject.toml`
      pinned `fastmcp==4.2.6`;
    * `tortoise/mcp_client.py:973` — **already stale**: it said the client dist pins
      `fastmcp-slim==3.4.6` while base pinned `==3.4.10`. Fixed by hand in `fc524ff`,
      and this is why the file is in the scan set — it was the highest-consequence
      home and the first cut of this guard could not see it;
    * `client/README.md:185-190` §Version coupling — **true at base, and the one that
      carries a CLAIM as well as a literal**: it quoted both live pins
      (`fastmcp-slim[client]==3.4.10`, `fastmcp==4.2.6`) inside a sentence asserting the
      two are "deliberately NOT identical". So it fails twice over — the literal goes
      stale on a bump, and the sentence's assertion is falsified OUTRIGHT the moment the
      client moves to `4.2.6`. A scan for the literal alone would leave that claim
      unchecked, which is why this home had to change in this PR and not on a later one;
    * `docs/client-server-split.md` §4 — **true at base**, same shape: the dependency
      inventory's `fastmcp-slim[client]==3.4.10` row.

    ⛔ "Already stale" is not the same as "the real ones". A copy that is still correct
    at base is exactly what a reader trusts, and the README case shows the harder half:
    some of these passages assert a RELATION between the pins, not just a version, so a
    literal scan finds them and still cannot tell you the relation stopped holding.

    ⛔ WHAT THIS GUARD DOES NOT CATCH, stated so nobody reads its green as more: a
    stale *citation* — text that points at a comment which no longer says what was
    quoted — a restatement that omits `==` ("pins `fastmcp-slim[client]` 4.2.6"), and
    a restatement in any file outside `_PIN_PROSE_HOMES`. The first was real in this
    change's history (`.github/dependabot.yml` quoted a comment the bump had rewritten)
    and is still uncaught, because a literal scan cannot see a citation. The third was
    also real, in `tortoise/mcp_client.py:973` — that file is now IN the scan set for
    exactly that reason. The residual is therefore any file outside
    `_PIN_PROSE_HOMES`, INCLUDING files this change touched (`CHANGELOG.md` is one) and
    this test file's own comments, which carry the literal as an example — not "files
    nobody has needed to touch yet". The scan set is what the rule covers; it is not
    proof the tree is free of copies.

    The rule those files must state instead is version-free and NOT an equality
    claim: each dist owns its pin in its own `pyproject.toml`, and the two are not
    required to match (#15311 reversed the "lockstep" reading; #15310 is the
    batch that re-matched them). Naming a version — or asserting the pins are
    equal — is what keeps going stale across the next bump.
    """
    text = (REPO_ROOT / _PIN_REQUIREMENT).read_text(encoding="utf-8")
    declared = tomllib.loads(text).get("project", {}).get("dependencies") or []
    required = [hit for dep in declared for hit in _PIN_LITERAL.findall(dep)]
    assert required, (
        f"{_PIN_REQUIREMENT} declares no `fastmcp…==X.Y.Z` requirement — this guard "
        "would be vacuous, and the client dist would ship with no protocol pin at all"
    )
    # ⛔ Compare the PARSED requirement against the RAW file, never the SHAPE of a line.
    # The invariant is "the literal appears only in `[project].dependencies`"; asserting
    # that its line starts with a quote instead would RED a legitimate reformatting of
    # the array (one line rather than one-per-line) and report it as a prose copy that
    # does not exist — a false red with a false diagnosis, which is worse than no guard.
    seen = [hit for line in text.splitlines() for hit in _PIN_LITERAL.findall(line)]
    stray = list(seen)
    for hit in required:
        stray.remove(hit)
    assert not stray, (
        f"{_PIN_REQUIREMENT} restates the pin outside `[project].dependencies`: "
        f"{stray}. A copy in a comment is never updated by a dependency tool, so the "
        "next bump leaves a false statement in the tree (#15310)"
    )

    restated = [
        f"{rel}:{n}: {line.strip()}"
        for rel in _PIN_PROSE_HOMES
        for n, line in enumerate(
            (REPO_ROOT / rel).read_text(encoding="utf-8").splitlines(), 1)
        if _PIN_LITERAL.search(line)
    ]
    assert not restated, (
        "the protocol pin is restated in prose, where no dependency tool updates it — "
        "state the rule version-free (each dist owns its pin; the two need not match) "
        "and point at the requirement line instead (#15310):\n  " + "\n  ".join(restated)
    )


def test_closed_port_requires_transport_evidence():
    import httpx

    from client.verify_client_transport import _cause_chain, _is_connection_failure

    # The engine's MCP version can differ from the wheel's. Reproduce the
    # wrapper and task group from fastmcp-slim 4.2.10 without importing it.
    class MCPError(Exception):
        pass

    timeout = MCPError("Timed out while waiting for response.")
    assert not _is_connection_failure(timeout, httpx)
    connect = httpx.ConnectTimeout("")
    timeout.__context__ = ExceptionGroup("unhandled errors in a TaskGroup", [connect])
    assert _is_connection_failure(timeout, httpx)

    for name in ("ConnectError", "NetworkError", "TransportError"):
        application_error = type(name, (Exception,), {})("failed before transport")
        timeout.__context__ = ExceptionGroup("task failure", [application_error])
        assert not _is_connection_failure(timeout, httpx)

    timeout.__context__ = ExceptionGroup("task failure", [httpx.ConnectError("refused")])
    assert _is_connection_failure(timeout, httpx)

    for error in (
        TypeError('Invalid "auth" argument'),
        AttributeError("'dict' object has no attribute 'model_dump'"),
        ImportError("missing client dependency"),
        RuntimeError("unknown failure"),
        TimeoutError(),
        httpx.ReadTimeout(""),
    ):
        wrapper = RuntimeError("Client failed to connect")
        wrapper.__cause__ = error
        assert not _is_connection_failure(wrapper, httpx)
        timeout.__context__ = ExceptionGroup("mixed failures", [connect, error])
        assert not _is_connection_failure(timeout, httpx)

    # Distinct httpx2-like fork must match only its own ConnectTimeout class.
    import asyncio
    import types

    class FakeConnectTimeout(Exception):
        pass

    class FakeConnectError(Exception):
        pass

    fake_fork = types.SimpleNamespace(
        ConnectError=FakeConnectError, ConnectTimeout=FakeConnectTimeout
    )
    fake_wrapped = MCPError("Timed out while waiting for response.")
    fake_wrapped.__context__ = ExceptionGroup("tg", [FakeConnectTimeout("")])
    assert _is_connection_failure(fake_wrapped, fake_fork)
    assert not _is_connection_failure(fake_wrapped, httpx)
    httpx_wrapped = MCPError("Timed out while waiting for response.")
    httpx_wrapped.__context__ = ExceptionGroup("tg", [httpx.ConnectTimeout("")])
    assert not _is_connection_failure(httpx_wrapped, fake_fork)

    disqualifiers = (
        lambda: TypeError('Invalid "auth" argument'),
        lambda: AttributeError("'dict' object has no attribute 'model_dump'"),
        lambda: ImportError("missing client dependency"),
    )
    for fork in (httpx, fake_fork):
        for make_err in disqualifiers:
            # 1. Transport before disqualifier via __cause__.
            connect_cause = fork.ConnectTimeout("")
            connect_cause.__cause__ = make_err()
            assert not _is_connection_failure(connect_cause, fork)
            wrapped_cause = MCPError("Timed out while waiting for response.")
            wrapped_cause.__context__ = ExceptionGroup("tg", [connect_cause])
            assert not _is_connection_failure(wrapped_cause, fork)

            # 2. Transport with transport __cause__ and disqualifier __context__.
            connect_ctx = fork.ConnectTimeout("")
            connect_ctx.__cause__ = ConnectionRefusedError()
            connect_ctx.__context__ = make_err()
            wrapped_ctx = MCPError("Timed out while waiting for response.")
            wrapped_ctx.__context__ = ExceptionGroup("tg", [connect_ctx])
            assert not _is_connection_failure(wrapped_ctx, fork)

            # 3. Disqualifier before transport.
            err_first = make_err()
            err_first.__cause__ = fork.ConnectTimeout("")
            assert not _is_connection_failure(err_first, fork)
            wrapped_err = MCPError("Timed out while waiting for response.")
            wrapped_err.__context__ = ExceptionGroup("tg", [err_first])
            assert not _is_connection_failure(wrapped_err, fork)

            # 4. Disqualifier on singleton ExceptionGroup's own __context__ and __cause__.
            group_ctx = ExceptionGroup("tg", [fork.ConnectTimeout("")])
            group_ctx.__context__ = make_err()
            wrapped_group_ctx = MCPError("Timed out while waiting for response.")
            wrapped_group_ctx.__context__ = group_ctx
            assert not _is_connection_failure(wrapped_group_ctx, fork)

            group_cause = ExceptionGroup("tg", [fork.ConnectTimeout("")])
            group_cause.__cause__ = make_err()
            wrapped_group_cause = MCPError("Timed out while waiting for response.")
            wrapped_group_cause.__context__ = group_cause
            assert not _is_connection_failure(wrapped_group_cause, fork)

    # Mixed group masked behind a transport error must fail closed.
    masked_mixed = httpx.ConnectTimeout("")
    masked_mixed.__context__ = ExceptionGroup(
        "mixed", [ConnectionRefusedError(), RuntimeError("other")]
    )
    assert not _is_connection_failure(masked_mixed, httpx)

    # Truncation with transport at the front and a disqualifier past node 25 fails closed.
    long_head = httpx.ConnectTimeout("")
    tail = long_head
    for _ in range(25):
        nxt = RuntimeError("intermediate link")
        tail.__cause__ = nxt
        tail = nxt
    tail.__cause__ = TypeError('Invalid "auth" argument')
    assert not _is_connection_failure(long_head, httpx)

    # A small cycle containing a transport error is not misclassified as truncated.
    small_a = httpx.ConnectTimeout("")
    small_b = RuntimeError("wrap")
    small_a.__cause__ = small_b
    small_b.__cause__ = small_a
    assert _is_connection_failure(small_a, httpx)

    # Model FastMCP 4.2.10 + anyio closed-port tree: MCPError (suppress=False)
    # -> ExceptionGroup (suppress=True) -> [ConnectTimeout -> TimeoutError ->
    # CancelledError('deadline exceeded')] with CancelledError('cancel scope')
    # on ExceptionGroup.__context__.
    for fork in (httpx, fake_fork):
        timeout_leaf = TimeoutError()
        deadline_cancel = asyncio.CancelledError("deadline exceeded")
        timeout_leaf.__context__ = deadline_cancel
        connect_node = fork.ConnectTimeout("")
        connect_node.__cause__ = timeout_leaf
        grp = ExceptionGroup("unhandled errors in a TaskGroup", [connect_node])
        grp.__suppress_context__ = True
        grp.__context__ = asyncio.CancelledError("Cancelled via cancel scope")
        mcp_err = MCPError("Timed out while waiting for response.")
        mcp_err.__context__ = grp
        assert _is_connection_failure(mcp_err, fork)

    # Control-flow BaseExceptions must never certify a closed-port failure.
    control_flow = (
        lambda: SystemExit(1),
        lambda: KeyboardInterrupt(),
        lambda: asyncio.CancelledError(),
        lambda: GeneratorExit(),
    )
    for fork in (httpx, fake_fork):
        for make_term in control_flow:
            try:
                try:
                    raise fork.ConnectTimeout("")
                finally:
                    raise make_term() from None
            except BaseException as caught:
                assert not _is_connection_failure(caught, fork)

            try:
                try:
                    raise fork.ConnectTimeout("")
                finally:
                    raise make_term()
            except BaseException as caught:
                assert not _is_connection_failure(caught, fork)

        # Non-Exception BaseExceptionGroup wrapped inside an Exception fails closed.
        bg = BaseExceptionGroup("bg", [asyncio.CancelledError()])
        bg.__context__ = fork.ConnectTimeout("")
        outer_bg = MCPError("Timed out while waiting for response.")
        outer_bg.__context__ = bg
        assert not _is_connection_failure(outer_bg, fork)

        # Process termination/interruption/generator exit behind transport fails closed.
        for make_fatal in (
            lambda: SystemExit(1),
            lambda: KeyboardInterrupt(),
            lambda: GeneratorExit(),
        ):
            connect_fatal = fork.ConnectTimeout("")
            connect_fatal.__cause__ = make_fatal()
            assert not _is_connection_failure(connect_fatal, fork)

        # Suppressed transport context on an Exception cleanup failure grants no evidence.
        try:
            try:
                raise fork.ConnectTimeout("")
            finally:
                raise RuntimeError("cleanup failed") from None
        except RuntimeError as caught:
            assert not _is_connection_failure(caught, fork)

    # A >25-node suppressed __context__ tail behind a 1-node evidence graph fails closed.
    suppressed_head = httpx.ConnectTimeout("")
    suppressed_head.__suppress_context__ = True
    suppressed_tail: BaseException = suppressed_head
    for _ in range(25):
        nxt = RuntimeError("suppressed link")
        suppressed_tail.__context__ = nxt
        suppressed_tail = nxt
    suppressed_tail.__context__ = TypeError('Invalid "auth" argument')
    assert not _is_connection_failure(suppressed_head, httpx)

    # Any non-Exception node is a terminal barrier for positive evidence, even
    # when wrapped inside Exception or ExceptionGroup layers.
    class CustomControlFlow(BaseException):
        pass

    for fork in (httpx, fake_fork):
        try:
            try:
                try:
                    raise fork.ConnectTimeout("")
                finally:
                    raise asyncio.CancelledError("cancelled during cleanup")
            except asyncio.CancelledError as cancel:
                raise RuntimeError("wrapped cancellation cause") from cancel
        except RuntimeError as wrapped_cause:
            assert not _is_connection_failure(wrapped_cause, fork)

        try:
            try:
                try:
                    raise fork.ConnectTimeout("")
                finally:
                    raise asyncio.CancelledError("cancelled during cleanup")
            except asyncio.CancelledError:
                raise RuntimeError("wrapped cancellation context")  # noqa: B904
        except RuntimeError as wrapped_ctx:
            assert not _is_connection_failure(wrapped_ctx, fork)

        inner_cancel = asyncio.CancelledError("cancelled")
        inner_cancel.__context__ = fork.ConnectTimeout("")
        inner_wrap = RuntimeError("task failed")
        inner_wrap.__cause__ = inner_cancel
        outer_grp = MCPError("Timed out while waiting for response.")
        outer_grp.__context__ = ExceptionGroup("tg", [inner_wrap])
        assert not _is_connection_failure(outer_grp, fork)

        custom_cf = CustomControlFlow("custom control flow")
        custom_cf.__context__ = fork.ConnectTimeout("")
        wrapped_custom = RuntimeError("wrapped custom")
        wrapped_custom.__cause__ = custom_cf
        assert not _is_connection_failure(wrapped_custom, fork)

        # Masked non-Exception BaseExceptionGroup behind transport fails closed.
        connect_bg = fork.ConnectTimeout("")
        connect_bg.__context__ = BaseExceptionGroup("bg", [asyncio.CancelledError()])
        assert not _is_connection_failure(connect_bg, fork)

    cycle = RuntimeError()
    cycle.__cause__ = cycle
    assert _cause_chain(cycle) == [cycle]
    deep = ConnectionRefusedError()
    for _ in range(30):
        deep = ExceptionGroup("nested", [deep])
    assert not _is_connection_failure(deep, httpx)
