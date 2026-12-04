"""Client re-export surface + end-to-end wheel acceptance gate (#526, PR #1313).

(a) The `tortoise_client` shim must re-export exactly the canonical driver
    API from `tortoise.mcp_client` (available, call_tool, get_client,
    list_tools, status) — the client-first import surface. The re-exported
    names must BE the mcp_client objects (identity), not copies.
(b) The fixed `client/verify_client.sh` acceptance gate must PASS against a
    freshly built wheel, run from a NEUTRAL CWD (the repo tree must never
    shadow the installed wheel). Network + slow — marked `slow` (excluded
    from the fast suite) and skipped when a wheel build isn't feasible.
(c) The client and server declare the SAME `fastmcp` protocol version, or the
    divergence is declared with the bump that closes it (#15294).
    `docs/client-server-split.md` §4/§5 state the parity as an invariant; prose
    cannot red, so this section is the observable the duplicated `==3.4.6`
    literals used to provide before #15294 replaced them with a claim.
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


# --- (c) client/server `fastmcp` protocol PIN PARITY (#15294) -----------------
#
# `docs/client-server-split.md` §4/§5 hold the two distributions' protocol pins
# at the SAME version — the client's `fastmcp-slim[client]` at exactly the
# server's `fastmcp` — which is also the vendor's own coupling: every `fastmcp`
# release declares `fastmcp-slim[client,server]==<its own version>` (checked
# against PyPI's JSON metadata for 3.4.6 and 3.4.10).
#
# #15294 bumped the client pin one patch ahead of the server and, in the same
# change, replaced the duplicated `==3.4.6` literals that had made the drift
# OBSERVABLE with prose asserting the invariant. That is why this guard exists:
# the desync the previous lane measured left 609 tests plus
# `client/verify_client.sh` green, because nothing compared the two pins.
#
# Fail-closed on every arm — each fails rather than passes when it cannot answer:
#   * a declaration that is not an exact `==` pin (a range, an unparseable
#     requirement, an absent dependency) is RED, because a range cannot be
#     compared for parity and an equality check that silently finds no pin would
#     certify nothing;
#   * pins that differ and are not in ``_DECLARED_DESYNCS`` are RED — that is
#     the one-sided bump class this PR is;
#   * a declared pair whose entry names no tracking PR is RED, so the escape
#     hatch cannot decay into a silent allowlist;
#   * a declared entry that no longer describes the live pair is RED — either the
#     live pins diverge and the pair is undeclared (the drift), or they have
#     reconciled and the entry is a dead permission whose staged-rollout wording
#     is now false in the doc, the README and this dist's comment.
#
# The predicate's discriminating power is pinned too
# (``test_the_pin_parity_guard_rejects_an_undeclared_desync``), so an edit that
# neuters it reds here instead of certifying a drift it no longer sees.
CLIENT_PYPROJECT = CLIENT_DIR / "pyproject.toml"
SERVER_PYPROJECT = REPO_ROOT / "pyproject.toml"
CLIENT_PROTOCOL_DIST = "fastmcp-slim"
SERVER_PROTOCOL_DIST = "fastmcp"

# A one-sided bump is a RELEASE WINDOW, not a licence to diverge: the two dists
# are bumped by SEPARATE dependabot PRs, so either can land a patch ahead of the
# other and the set closes when the partner lands. Each entry therefore names the
# pair AND the bumps that close it; any other unequal pair is the drift this
# section exists to catch.
#
# An entry describes the live pair — it is NOT a standing permission. Once the
# partner bump lands the pins are equal and the entry is dead, so deleting it is
# required (`test_every_declared_desync_is_the_live_pair`), and that deletion is
# where the "staged rollout / one patch ahead" wording the entry describes gets
# edited in the same commit. Without that, the prose the window is stated in is
# the one statement in this section nothing could red on — the defect class
# #15294 was reviewed for, one commit later.
_DECLARED_DESYNCS: dict[tuple[str, str], str] = {
    ("3.4.10", "3.4.6"): (
        "#15294 moves the CLIENT to fastmcp-slim[client]==3.4.10 while the "
        "server's root pin stays fastmcp==3.4.6. The server-side members of the "
        "3.4.10 set are #15281 (root `fastmcp`) and #15283 (root "
        "`fastmcp-slim`); the pair reconciles when they land."
    ),
}

# `name[extras] op version` — the PEP 508 subset these two declarations use.
_REQUIREMENT = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*"
    r"(?P<op>===|==|~=|!=|<=|>=|<|>)?\s*(?P<version>[^\s;,]*)$"
)
_VERSION = re.compile(r"^\d+(?:\.\d+)+$")


def _requirement_for(path: Path, distribution: str) -> str:
    """The single `[project].dependencies` requirement line for `distribution`."""
    dependencies = (
        tomllib.loads(path.read_text(encoding="utf-8")).get("project", {}).get("dependencies")
    )
    assert isinstance(dependencies, list) and dependencies, (
        f"{path} carries no [project].dependencies list — the pin-parity check "
        "cannot read a pin that was renamed or hoisted out of it"
    )
    matches = []
    for dependency in dependencies:
        match = _REQUIREMENT.match(str(dependency).strip())
        if match is not None and match.group("name").lower() == distribution:
            matches.append(str(dependency))
    assert len(matches) == 1, (
        f"{path} declares {len(matches)} `{distribution}` requirement(s) "
        f"({matches}); the parity check compares exactly one"
    )
    return matches[0]


def _exact_pin(path: Path, distribution: str) -> str:
    """The version `path` pins `distribution` to, or a failure explaining why not."""
    dependency = _requirement_for(path, distribution)
    match = _REQUIREMENT.match(dependency.strip())
    assert match is not None  # _requirement_for only returns matching lines
    operator, version = match.group("op"), match.group("version")
    assert operator == "==" and _VERSION.match(version or ""), (
        f"{path} declares `{distribution}` as {dependency!r}; the parity is "
        "compared on an EXACT `==` pin — a range makes the comparison "
        "meaningless and an unparseable pin would certify nothing"
    )
    return version


def _pin_parity_defect(client_version: str, server_version: str) -> str | None:
    """`None` when the pair is in lockstep or declared; the defect text otherwise."""
    if client_version == server_version:
        return None
    if (client_version, server_version) in _DECLARED_DESYNCS:
        return None
    return (
        f"PROTOCOL PIN DRIFT: client `{CLIENT_PROTOCOL_DIST}[client]=={client_version}` "
        f"vs server `{SERVER_PROTOCOL_DIST}=={server_version}`. "
        "docs/client-server-split.md §4/§5 holds them at the SAME version (the "
        "vendor's own coupling), so a divergence must be either closed here or "
        "declared in this module's _DECLARED_DESYNCS with the bump that closes "
        "it. Prose asserting the invariant is what #15294 removed — it could "
        "not red."
    )


def test_client_and_server_pins_are_readable_exact_pins():
    """Both declarations exist and are exact pins (a failure here is a FINDING)."""
    assert _exact_pin(CLIENT_PYPROJECT, CLIENT_PROTOCOL_DIST)
    assert _exact_pin(SERVER_PYPROJECT, SERVER_PROTOCOL_DIST)


def test_client_and_server_protocol_pins_are_in_lockstep_or_declared():
    """The invariant the docs state, checked against the tree rather than prose."""
    defect = _pin_parity_defect(
        _exact_pin(CLIENT_PYPROJECT, CLIENT_PROTOCOL_DIST),
        _exact_pin(SERVER_PYPROJECT, SERVER_PROTOCOL_DIST),
    )
    assert defect is None, defect


def test_the_pin_parity_guard_rejects_an_undeclared_desync():
    """Non-vacuity: the predicate reds a pair it has not been told about.

    Without this, a predicate that grew a `return None` early would let every
    other assertion here pass over any drift at all.
    """
    defect = _pin_parity_defect("9.9.9", "9.9.8")
    assert defect is not None, (
        "the pin-parity predicate accepted an undeclared divergence — it can no "
        "longer fail, so every green in this section certifies nothing"
    )
    assert "9.9.9" in defect and "9.9.8" in defect, (
        "the defect text must name BOTH versions for the failure to be "
        f"actionable; got: {defect}"
    )


def test_the_pin_parity_guard_accepts_equality_and_every_declared_pair():
    """The two legitimate greens, so the guard is not merely always-red."""
    assert _pin_parity_defect("3.4.10", "3.4.10") is None
    for client_version, server_version in _DECLARED_DESYNCS:
        assert _pin_parity_defect(client_version, server_version) is None


def _desync_declaration_defect(
    client_version: str,
    server_version: str,
    declared: dict[tuple[str, str], str] | None = None,
) -> str | None:
    """`None` when the declaration table describes this pair; the defect otherwise.

    `declared` is injectable so the arms below are exercised on a table the test
    controls: a dead entry and an undeclared divergence must red no matter what
    the live window happens to be, and pinning that on the real table would make
    the non-vacuity check expire with the window.
    """
    table = _DECLARED_DESYNCS if declared is None else declared
    if client_version == server_version:
        if not table:
            return None
        return (
            f"DEAD _DECLARED_DESYNCS ENTRY: client `{CLIENT_PROTOCOL_DIST}[client]` "
            f"and server `{SERVER_PROTOCOL_DIST}` are BOTH {client_version}, so the "
            f"staged rollout is closed and {sorted(table)} describes a window that "
            "no longer exists. Delete the entry AND the 'staged rollout / one patch "
            "ahead' wording it describes (this file's comments, "
            "docs/client-server-split.md §4/§5, client/README.md) in the same commit "
            "— otherwise the doc keeps asserting a window that has closed, which is "
            "the unobservable prose this guard exists to replace."
        )
    if (client_version, server_version) in table:
        return None
    return (
        f"UNDECLARED STAGED ROLLOUT: the live pins diverge — client "
        f"`{CLIENT_PROTOCOL_DIST}[client]=={client_version}` vs server "
        f"`{SERVER_PROTOCOL_DIST}=={server_version}` — but that pair is not in "
        f"_DECLARED_DESYNCS ({sorted(table)}). Close the divergence here, or record "
        "the pair with the bumps that close it."
    )


def test_every_declared_desync_is_the_live_pair():
    """The table is a description of the live window — dead entries red."""
    defect = _desync_declaration_defect(
        _exact_pin(CLIENT_PYPROJECT, CLIENT_PROTOCOL_DIST),
        _exact_pin(SERVER_PYPROJECT, SERVER_PROTOCOL_DIST),
    )
    assert defect is None, defect


def test_the_desync_declaration_guard_rejects_dead_and_undeclared_entries():
    """Non-vacuity for both arms, on a table the test controls."""
    live = ("3.4.10", "3.4.6")
    stale = {"9.9.9": "#1"}
    dead = _desync_declaration_defect("9.9.9", "9.9.9", stale)
    assert dead is not None, (
        "a declaration whose pair is now in lockstep was accepted — a dead entry "
        "would re-permit a pair forever and its staged-rollout wording never reds"
    )
    undeclared = _desync_declaration_defect("9.9.9", "9.9.8", stale)
    assert undeclared is not None, (
        "an undeclared divergence was accepted — the table can no longer fail"
    )
    assert _desync_declaration_defect(*live, {live: "#15281, #15283"}) is None
    assert _desync_declaration_defect("9.9.9", "9.9.9", {}) is None


def test_every_declared_desync_names_the_bump_that_closes_it():
    """A declared window carries its tracking PR; a bare pair is an allowlist."""
    for (client_version, server_version), reason in _DECLARED_DESYNCS.items():
        assert client_version != server_version, (
            f"{client_version}/{server_version} is declared as a desync but is a "
            "lockstep pair — the entry is dead and hides that it is"
        )
        assert _VERSION.match(client_version) and _VERSION.match(server_version), (
            f"{client_version}/{server_version} is not a version pair"
        )
        assert re.search(r"#\d+", reason), (
            f"declared desync {client_version}/{server_version} names no tracking "
            f"bump ({reason!r}) — an undeclared-by-issue escape hatch silently "
            "permits the drift forever"
        )
