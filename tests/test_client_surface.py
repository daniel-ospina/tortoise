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
from typing import NamedTuple

import pytest
from packaging.version import InvalidVersion, Version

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
# server's `fastmcp` — which is also the vendor's own coupling: since 3.3.0,
# when `fastmcp` became a meta-package over `fastmcp-slim`, every `fastmcp`
# release declares `fastmcp-slim[client,server]==<its own version>` (before
# 3.3.0 it declared no `fastmcp-slim` dependency — checked against PyPI's JSON
# metadata for 3.2.0, 3.3.0, 3.4.6 and 3.4.10, 2026-12-05).
#
# #15294 bumped the client pin one patch ahead of the server and, in the same
# change, replaced the duplicated `==3.4.6` literals that had made the drift
# OBSERVABLE with prose asserting the invariant. That is why this guard exists:
# the desync the previous lane measured left 609 tests plus
# `client/verify_client.sh` green, because nothing compared the two pins.
#
# ONE predicate, every arm fail-closed — each returns a defect rather than
# passing when it cannot answer:
#   * a declaration that is not an exact `==` pin (a range, an unparseable
#     requirement, an absent dependency) is RED, because a range cannot be
#     compared for parity and an equality check that silently finds no pin would
#     certify nothing;
#   * pins that differ and are not in ``_DECLARED_DESYNCS`` are RED — that is
#     the one-sided bump class this PR is;
#   * a declared pair that names no CLOSING bump (or names only the PR that
#     OPENED the window) is RED, so the escape hatch cannot decay into a silent
#     allowlist;
#   * a declared entry that no longer describes the live pair is RED — the pins
#     have reconciled and the entry is now a dead permission;
#   * the WINDOW WORDING must track the window in BOTH directions (present iff
#     the pins differ). That arm is what makes the prose observable instead of
#     merely described: a table-only guard goes green the moment the entry is
#     deleted, leaving the sentence stating a window that has closed.
#
# The predicate's discriminating power is pinned too
# (``test_the_pin_guard_rejects_every_state_it_must_and_permits_both_greens``),
# so an edit that neuters it reds here instead of certifying a drift it can no
# longer see.
CLIENT_PYPROJECT = CLIENT_DIR / "pyproject.toml"
SERVER_PYPROJECT = REPO_ROOT / "pyproject.toml"
DOCS_SPLIT = REPO_ROOT / "docs" / "client-server-split.md"
CLIENT_PROTOCOL_DIST = "fastmcp-slim"
SERVER_PROTOCOL_DIST = "fastmcp"

# The artifacts carrying a sentence about the ROLLOUT WINDOW itself, and the
# exact STATE CLAUSE each uses for it — deliberately not the heading, not the
# generic phrase, and NOT DIRECTION-BEARING. A heading or a rule sentence ("in a
# staged rollout it may lead by a patch", which stays true forever) must never be
# keyed: closing the window correctly keeps the RULE and deletes the STATE. And a
# clause that says which side leads would refuse the correct prose in a reverse
# window (a root-side bump landing first, which is the likely next event: root
# `uv` is grouped, `/client` `pip` is a separate ecosystem), so the clauses below
# name the window WITHOUT naming a direction — the version literals state that.
# The LEVEL is part of the pattern for the same reason: dependabot sets no
# `update-types`, so a 3.5.0 window is a MINOR one, and a marker hard-coded to
# "patch" would refuse the only correct sentence.
_WINDOW_WORDING: dict[Path, tuple[re.Pattern[str], ...]] = {
    # The several spellings of ONE statement, and BOTH artifacts are graded against
    # ALL of them: the patterns were once keyed one-per-artifact, so a close that
    # rewrote the paragraph in the other file's phrasing ("one patch ahead" in the
    # docs, "the state this doc was written against" in client/pyproject.toml) left
    # a live window assertion ungraded. Near-synonyms are the residue a close
    # actually leaves — "the client is one patch AHEAD of the server" is the
    # sentence this branch itself shipped for nine commits.
    CLIENT_PYPROJECT: (
        re.compile(
            r"\b(?:they|the two|the client|the server)\s+(?:is|are)\s+one\s+"
            r"(?:patch|minor|major)\s+(?:apart|ahead|behind)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"the state this doc\s+(?:is|was)\s+written against", re.IGNORECASE
        ),
    ),
    DOCS_SPLIT: (
        re.compile(
            r"\b(?:they|the two|the client|the server)\s+(?:is|are)\s+one\s+"
            r"(?:patch|minor|major)\s+(?:apart|ahead|behind)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"the state this doc\s+(?:is|was)\s+written against", re.IGNORECASE
        ),
    ),
}

# A one-sided bump is a RELEASE WINDOW, not a licence to diverge: the two dists
# are bumped by SEPARATE dependabot PRs (one ecosystem each), so one can land a
# patch or a minor ahead of the other and the set closes when the partner lands.
#
# The table is EMPTY right now, and that is the state the guard must hold: the
# 3.4.10 pair closed on both sides (#15281/#15283 landed), so the declaration
# #15294 originally recorded here was deleted together with the staging wording
# it described — which is exactly what the DEAD-entry red below demands, and the
# reason the wording is machine-checked at all.
#
# An entry describes the LIVE pair — it is NOT a standing permission. While a
# window is open, the entry names the PR that opened it and the bumps that close
# it, and the window's own wording must be present in `_WINDOW_WORDING`'s
# artifacts (absent once the pins are equal).
class _DeclaredDesync(NamedTuple):
    """The PR that OPENED a one-sided window, and the bumps that CLOSE it."""

    opened_by: str
    closes: tuple[str, ...]


_DECLARED_DESYNCS: dict[tuple[str, str], _DeclaredDesync] = {}

# `name[extras] op version` — the PEP 508 subset these two declarations use.
_REQUIREMENT = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*"
    r"(?P<op>===|==|~=|!=|<=|>=|<|>)?\s*(?P<version>[^\s;,]*)$"
)
# The CHARACTER SPAN of a version, not a decision about which spellings are equal:
# `packaging.version.Version` decides equality. A trailing sentence period is left
# unmatched (a separator must be followed by an alphanumeric), so `pins `X==3.4.6`.`
# still reads as the literal plus its full stop.
_VERSION_TOKEN = r"\d+(?:\.\d+)+(?:[-._+]?[A-Za-z0-9]+)*"

_VERSION = re.compile(rf"{_VERSION_TOKEN}$")


def _version_key(text: str) -> Version | None:
    """`text` as a PEP 440 version, or None when it is not one."""
    try:
        return Version(text)
    except InvalidVersion:
        return None


def _same_version(left: str, right: str) -> bool:
    """True only when both parse and are the SAME PEP 440 version.

    PEP 440 gives one version many spellings — `3.4.10-1` is `3.4.10.post1`,
    `3.4.10_rc1` is `3.4.10rc1`, `3.4.10-ALPHA1` is `3.4.10a1` — so a hand-rolled
    grammar that enumerates the forms keeps not enumerating one, and every missed
    form certifies a stale pin CLEAN. Two cycles of review found four such forms
    between them (`-1`, `-rc1`, `-alpha1`, `_post1`), which is the tell that the
    grammar was the defect: compare through the canonical parser instead.

    An unparseable value is never equal: "I cannot tell" is not "clean".
    """
    left_key, right_key = _version_key(left), _version_key(right)
    return left_key is not None and right_key is not None and left_key == right_key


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
    assert operator == "==" and _version_key(version or "") is not None, (
        f"{path} declares `{distribution}` as {dependency!r}; the parity is "
        "compared on an EXACT `==` pin — a range makes the comparison "
        "meaningless and an unparseable pin would certify nothing"
    )
    return version


_ISSUE_REF = re.compile(r"^#\d+$")


def _window_wording_defects(open_window: bool, texts: dict[Path, str]) -> list[str]:
    """The window sentence must be present iff the pins actually differ."""
    defects = []
    for path, markers in _WINDOW_WORDING.items():
        text = texts.get(path)
        if text is None:
            defects.append(
                f"UNGRADED ARTIFACT: no text was read or injected for {path}, so its "
                "window wording was not graded at all."
            )
            continue
        found = next((marker for marker in markers if marker.search(text)), None)
        if open_window and found is None:
            defects.append(
                f"MISSING STAGED-ROLLOUT WORDING: the live pins differ, but {path} "
                f"carries no `{markers[0].pattern}` clause — and a declared window must "
                "also be stated where a reader looks."
            )
        elif not open_window and found is not None:
            defects.append(
                f"STALE STAGED-ROLLOUT WORDING: the live pins are EQUAL, so the "
                f"window is closed, but {path} still carries `{found.pattern}`. "
                "Delete the whole staged-rollout paragraph, including any version "
                "literals in it, together with any _DECLARED_DESYNCS entry it "
                "describes."
            )
    return defects


def _stated_pins(text: str) -> dict[str, set[str]]:
    """Every `dist -> {versions}` pin literal `text` states, via `_VERSION_LITERAL`.

    One scanner for every arm: the open-window pair check, the closed-window
    stale-literal check and the PyPI-page check all read the same pattern, so they
    cannot disagree about what a literal is (the drift that produced successive
    `==3.4.100` / `==3.4.10rc1` / spacing defects while two patterns coexisted).
    """
    found: dict[str, set[str]] = {}
    for match in _VERSION_LITERAL.finditer(text):
        found.setdefault(match.group("dist").split("[")[0].lower(), set()).add(
            match.group("version")
        )
    return found


def _stale_prose_defects(client_version: str, texts: dict[Path, str]) -> list[str]:
    """Any `this file <version>` statement that is not the live client pin.

    This is the pair's PROSE half: `client/pyproject.toml`'s comment says which
    side leads (`this file 3.4.10`), and no `dist==version` literal carries that
    number. It is graded in EVERY state, not only while the window is open,
    because the close deletes the window wording with the entry but not
    necessarily this number.

    Compared as a WHOLE version: a substring test (`f"this file {live}" in text`)
    read `this file 3.4.100` and `this file 3.4.10rc1` as the live `3.4.10` and
    certified both clean — in exactly the forms the literal scanner exists to
    catch.
    """
    defects = []
    for path, text in texts.items():
        for match in _PROSE_PIN.finditer(text):
            stated_version = match.group("version")
            if not _same_version(stated_version, client_version):
                defects.append(
                    f"STALE PROSE PIN IN {path}: it says `this file "
                    f"{stated_version}`, but the client pin is {client_version}. That "
                    "number is prose, so nothing else reds on it."
                )
    return defects


def _stated_pair_defects(
    client_version: str, server_version: str, texts: dict[Path, str]
) -> list[str]:
    """While the window is open, each keyed artifact must state the LIVE pair.

    The pair lives in prose while it is open, so a bump that only appends the new
    pair to `_DECLARED_DESYNCS` would otherwise leave both artifacts stating the
    previous version, two lines from the pin, certified by the test added to
    catch a stale pin. Direction is carried by the literals themselves, never by
    a sentence, so a reverse window costs nothing but this check.

    Versions are compared through `_stated_pins` and `_PROSE_PIN`, i.e. the whole
    captured version against the live one — never a prefix, a suffix or a
    substring.
    """
    if _same_version(client_version, server_version):
        # Still grade the prose half: the close deletes the window wording with the
        # entry, but not necessarily this number.
        return _stale_prose_defects(client_version, texts)
    live = {CLIENT_PROTOCOL_DIST: client_version, SERVER_PROTOCOL_DIST: server_version}
    # The client file's own client-pin literal IS its dependency line, so grading
    # it would certify the declaration (`_exact_pin` already does) and leave the
    # sentence's number free to rot — the comment could say "this file 3.4.9" two
    # lines above a `==3.4.10` pin. So it is anchored on its PROSE form plus the
    # server pin its comment states. The docs declare no pin of their own, so both
    # literals there are prose.
    required = {CLIENT_PYPROJECT: {SERVER_PROTOCOL_DIST: server_version}}
    defects = _stale_prose_defects(client_version, texts)
    for path, text in texts.items():
        stale = _stale_pin_literals(text, {client_version, server_version})
        if stale:
            defects.append(
                f"STALE PAIR IN {path}: the live pins are {client_version}/"
                f"{server_version}, but it restates {stale}, which is neither. A "
                "number that matches no side of the window is the stale pin this "
                "arm exists to catch."
            )
        stated = _stated_pins(text)
        missing = [
            f"`{dist}=={version}`"
            for dist, version in required.get(path, live).items()
            if not any(_same_version(version, s) for s in stated.get(dist, set()))
        ]
        if path == CLIENT_PYPROJECT and not _PROSE_PIN.search(text):
            missing.append(f"`this file {client_version}`")
        for literal in missing:
            defects.append(
                f"WINDOW PAIR NOT STATED: the live pins are {client_version}/"
                f"{server_version}, but {path} states no {literal} (it states "
                f"{ {d: sorted(v) for d, v in sorted(stated.items())} or 'nothing'} ). "
                "The pair lives in prose while the window is open, so update the "
                "sentence with the bump."
            )
    return defects


def _pypi_literal_defects(text: str) -> list[str]:
    """`client/README.md` ships as the PyPI long description: it carries no pin.

    A literal there is a stale number that cannot be corrected without a release,
    which is the whole reason #15294 removed it. Both partner bumps (#15281 /
    #15283) rewrite this section back to the literal form, so a conflict
    resolution can reintroduce one with CI green — this is the check that refuses
    it. It is a predicate rather than an inline assert so the non-vacuity test can
    grade it: an arm a lane can delete to clear its own red certifies nothing.
    """
    found = _pin_mentions(text)
    if not found:
        return []
    return [
        f"PYPI PAGE RESTATES THE PIN: client/README.md carries {found}; it ships as "
        "the PyPI long description, so state the RULE there and let "
        "_DECLARED_DESYNCS in this file record the pair."
    ]


def _pin_defects(
    client_version: str,
    server_version: str,
    *,
    declared: dict[tuple[str, str], _DeclaredDesync] | None = None,
    texts: dict[Path, str] | None = None,
) -> list[str]:
    """Every defect this pin pair carries; an empty list is the clean state.

    `declared` and `texts` are injectable so the arms below are exercised on a
    table and wording the test controls: a dead entry, an undeclared divergence
    and stale prose must red no matter what the live window happens to be, and
    pinning the non-vacuity checks on the real window would make them expire
    when it closes.
    """
    table = _DECLARED_DESYNCS if declared is None else declared
    rendered = (
        {path: path.read_text(encoding="utf-8") for path in _WINDOW_WORDING}
        if texts is None
        else texts
    )
    pair = (client_version, server_version)
    defects: list[str] = []
    # ONE decision about which state this is, through the same comparison every arm
    # uses: comparing the texts would call `3.4.10-1` / `3.4.10.post1` a divergence
    # and send a lane for a _DECLARED_DESYNCS entry the DEAD check could never retire.
    same = _same_version(client_version, server_version)
    if same:
        if table:
            defects.append(
                f"DEAD _DECLARED_DESYNCS ENTRY: client "
                f"`{CLIENT_PROTOCOL_DIST}[client]` and server "
                f"`{SERVER_PROTOCOL_DIST}` are BOTH {client_version}, so this staged "
                f"rollout is closed and {sorted(table)} describes a window that no "
                "longer exists. Delete the entry AND the 'staged rollout / one patch "
                "apart' STATE clause in client/pyproject.toml and in "
                "docs/client-server-split.md §4 — `client/README.md` carries the RULE "
                "only, so keep it — otherwise the doc keeps asserting a window that "
                "has closed."
            )
        # A pair literal in a keyed artifact is PURE prose once the pins are equal:
        # each declaration carries its own line, so a number left in the doc or in
        # the comment can only outlive the window. Both keyed artifacts are graded,
        # because in `client/pyproject.toml` the marker phrase and its numbers share
        # a sentence — the minimal edit that clears the STALE-WORDING red (reword
        # the phrase, keep the parenthetical) would otherwise leave a closed window
        # asserted with nothing reding. `_stated_pair_defects` cannot see this (that
        # arm is scoped to the OPEN window). A literal AT the reconciled version is
        # correct and passes.
        for path in _WINDOW_WORDING:
            stale_pair = _stale_pin_literals(rendered.get(path, ""), {client_version})
            if stale_pair:
                defects.append(
                    f"STALE PAIR IN {path}: the pins are BOTH {client_version}, so the "
                    f"window is closed, but it still restates {stale_pair}, which is not "
                    f"the reconciled {client_version}. Delete that number together with "
                    "the staged-rollout paragraph. Two resolutions, decided by whether "
                    "the number is LIVE: delete it with that paragraph if it describes "
                    "this pin; or — for a HISTORICAL citation (a release that predates "
                    "the coupling), which is true and must be KEPT — reword it "
                    "NUMBER-FIRST (`since 3.3.0, when fastmcp became a meta-package`), "
                    "which states the same fact without asserting a pin. This arm is "
                    "fail-closed on the bare adjacency `fastmcp <version>` precisely "
                    "because it cannot tell the two apart."
                )
    else:
        # The RECORD is resolved the same way the state is: a declared window written
        # in another PEP 440 spelling is the SAME window, so a raw-text lookup told a
        # lane to record the pair it had already recorded.
        matched = next(
            (
                (key, entry)
                for key, entry in table.items()
                if _same_version(key[0], client_version)
                and _same_version(key[1], server_version)
            ),
            None,
        )
        entry = matched[1] if matched is not None else None
        if entry is None:
            defects.append(
                f"UNDECLARED STAGED ROLLOUT: the live pins diverge — client "
                f"`{CLIENT_PROTOCOL_DIST}[client]=={client_version}` vs server "
                f"`{SERVER_PROTOCOL_DIST}=={server_version}` — but that pair is not "
                f"in _DECLARED_DESYNCS ({sorted(table)}). Close the divergence here, "
                "or record the pair with the bumps that close it."
            )
        else:
            extra = sorted(set(table) - ({matched[0]} if matched is not None else set()))
            if extra:
                defects.append(
                    f"STALE _DECLARED_DESYNCS ENTRY: the table keeps {extra} besides "
                    f"the live pair {pair}. An entry describes the LIVE window only, "
                    "so any other pair is a standing permission that no state reds."
                )
            if not _ISSUE_REF.match(entry.opened_by):
                defects.append(
                    f"DECLARATION NAMES NO OPENING PR: {pair} records "
                    f"{entry.opened_by!r}, which is not an `#<number>` reference."
                )
            unusable = [ref for ref in entry.closes if not _ISSUE_REF.match(ref)]
            if unusable:
                defects.append(
                    f"DECLARATION NAMES NO CLOSING BUMP: {pair} records {unusable} "
                    "as closers, which are not `#<number>` references."
                )
            elif not entry.closes or set(entry.closes) == {entry.opened_by}:
                defects.append(
                    f"DECLARATION NAMES NO CLOSING BUMP: {pair} records "
                    f"{entry.opened_by} as the PR that OPENED the window but names "
                    f"{entry.closes or 'nothing'} as what closes it — an entry with "
                    "no separate closer is a standing permission (an allowlist), "
                    "not a window."
                )
    defects.extend(_window_wording_defects(not same, rendered))
    defects.extend(_stated_pair_defects(client_version, server_version, rendered))
    return defects


# A protocol-pin literal, e.g. `fastmcp==3.4.6` or `fastmcp-slim[client]==3.4.10`.
# PEP 508 permits whitespace around the operator, so spacing is part of the
# match: a scanner that only saw the unspaced form would certify
# `fastmcp == 3.4.6` clean.
# One version grammar for every scanner: the literal form and the prose form
# (`this file <version>`) must agree about where a version ENDS, or a pattern that
# stopped at the digits reads `3.4.10rc1` as `3.4.10` and certifies a suffix clean.
_VERSION_LITERAL = re.compile(
    r"(?P<dist>fastmcp(?:-slim)?(?:\[[^\]]*\])?)\s*==\s*"
    # The suffix belongs to the version: `3.4.10rc1` / `3.4.10.post1` are NOT
    # `3.4.10`, and a pattern that stopped at the digits certified them equal. A
    # trailing sentence period is still left unmatched (`.` alone is not a suffix),
    # so `pins `fastmcp==3.4.6`.` reads as the literal and its full stop.
    rf"(?P<version>{_VERSION_TOKEN})",
    # Same casing tolerance as `_PIN_MENTION`: a correct pair spelled
    # `FastMCP==3.4.6` is a TRUE sentence, and a case-sensitive sibling red it
    # (WINDOW PAIR NOT STATED) while the wider scanner accepted the same text.
    re.IGNORECASE,
)

# The pair's PROSE half: `client/pyproject.toml`'s comment says which side leads
# (`this file 3.4.10`), a number that no `dist==version` literal carries.
_PROSE_PIN = re.compile(
    # Tolerates the delimiters the sibling scanners tolerate: these files spell
    # literals in backticks, so `this file `3.4.9`` is the natural spelling and a
    # whitespace-only pattern missed it in BOTH directions — a stale prose pin
    # merged green, and a CORRECT `this file `3.4.10-1`` red.
    rf"this\s+file[\s`\"']*(?P<version>{_VERSION_TOKEN})",
    re.IGNORECASE,
)

def _stale_pin_literals(text: str, accepted: set[str]) -> list[str]:
    """Restated pins in `text` that are none of `accepted`, whole-version compared.

    ONE detection used by BOTH states: the closed state accepts only the
    reconciled version, the open state accepts either live pin. Grading the open
    state on PRESENCE alone shipped a stale number clean for the whole window —
    the days-long state in which the docs are hand-edited.
    """
    return sorted(
        {
            match.group(0)
            for match in _PIN_MENTION.finditer(text)
            if not any(_same_version(match.group("version"), ok) for ok in accepted)
        }
    )


def _pin_mentions(text: str) -> list[str]:
    """Every restated pin in `text`, in ANY requirement spelling.

    One scanner for the arms that must catch a stale NUMBER — the closed-state
    pair scan and the PyPI-page scan — so the two cannot disagree about what a
    restated pin is: an `==`-only scan certified `>=3.4.6` and "pins `fastmcp`
    at 3.4.6" clean while the wider arm refused them. The PARITY arms keep the
    `==`-only `_VERSION_LITERAL` on purpose: a parity claim needs an exact pin.
    """
    return sorted({match.group(0) for match in _PIN_MENTION.finditer(text)})


# The PyPI long description must carry NO version at all, so this scan is WIDER
# than the `==`-only parity pattern above: `>=3.4.6` / `~=3.4.6` / "pins
# `fastmcp-slim` at 3.4.6" are the same stale number in another spelling, and a
# `==`-only scan certified every one of them clean.
_PIN_MENTION = re.compile(
    rf"fastmcp(?:-slim)?(?:\[[^\]]*\])?[\s`]*"
    # A PROXIMITY, not an enumerated connector list: enumerating is what kept
    # losing (`to 3.4.6`, `version 3.4.6`, `at v3.4.6` each graded green while
    # `at 3.4.6` red). A dist name followed by an operator, or by a word that can
    # only introduce a version, plus an optional `v`, is a restated pin.
    # REPEATABLE, not applied once: `at version 3.4.6` stacks two connectors, and a
    # single-match group certified it clean in both the PyPI arm and the closed-state
    # pair arm while `at 3.4.6` and `version 3.4.6` red.
    rf"(?:(?:===|==|~=|!=|<=|>=|<|>)\s*|\b(?:at|to|version)\s+)*"
    rf"v?(?P<version>{_VERSION_TOKEN})",
    re.IGNORECASE,
)


def test_client_and_server_protocol_pins_are_in_lockstep_or_declared():
    """The invariant the docs state, checked against the tree rather than prose."""
    # The KEYED SET is part of the guard. Dropping a key silently un-keys an
    # artifact, which is how a STALE red gets "fixed" by editing the guard
    # instead of the sentence it is about.
    assert set(_WINDOW_WORDING) == {CLIENT_PYPROJECT, DOCS_SPLIT}, (
        "_WINDOW_WORDING no longer keys both artifacts that state the rollout "
        "window; an un-keyed artifact's window wording can never red."
    )
    # The PyPI long description states the RULE and carries no version.
    restated = _pypi_literal_defects((CLIENT_DIR / "README.md").read_text(encoding="utf-8"))
    assert not restated, "\n".join(restated)
    client_pin = _exact_pin(CLIENT_PYPROJECT, CLIENT_PROTOCOL_DIST)
    server_pin = _exact_pin(SERVER_PYPROJECT, SERVER_PROTOCOL_DIST)
    defects = _pin_defects(client_pin, server_pin)
    assert not defects, "\n".join(defects)


def test_the_pin_guard_rejects_every_state_it_must_and_permits_both_greens(tmp_path):
    """Non-vacuity on an injected table AND injected wording.

    Without this, a `_pin_defects` that grew an early `return []` would let the
    live assertion above pass over any drift at all.
    """
    closed = {path: "the rule, stated without any window sentence" for path in _WINDOW_WORDING}
    opened = {
        CLIENT_PYPROJECT: (
            "# ⚠️ STAGED ROLLOUT, not drift: ... and at\n"
            "# this commit they are one patch APART (this file 3.4.10, the root\n"
            '# `fastmcp==3.4.6`).\n'
            'dependencies = ["fastmcp-slim[client]==3.4.10", "httpx>=0.27"]'
        ),
        DOCS_SPLIT: (
            "- **Staged rollout — The state this doc is written against.** The two dists\n"
            "  are bumped by SEPARATE dependabot PRs. At this commit\n"
            "  `client/pyproject.toml` pins `fastmcp-slim[client]==3.4.10` while root\n"
            "  `pyproject.toml` still pins `fastmcp==3.4.6`."
        ),
    }
    live_entry = {("3.4.10", "3.4.6"): _DeclaredDesync("#15294", ("#15281", "#15283"))}

    # The two legitimate greens, so the guard is not merely always-red.
    assert _pin_defects("3.4.9", "3.4.9", declared={}, texts=closed) == []
    assert _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=opened) == []

    # An undeclared drift is the defect this whole section exists for.
    undeclared = _pin_defects("3.4.9", "3.4.8", declared={}, texts=opened)
    assert any("UNDECLARED" in d for d in undeclared), undeclared
    assert "3.4.9" in " ".join(undeclared) and "3.4.8" in " ".join(undeclared), (
        f"the defect must name BOTH versions to be actionable; got: {undeclared}"
    )

    # A declaration naming only the OPENING PR is an allowlist, not a window.
    opener_only = {("3.4.10", "3.4.6"): _DeclaredDesync("#15294", ())}
    assert any(
        "CLOSING BUMP" in d
        for d in _pin_defects("3.4.10", "3.4.6", declared=opener_only, texts=opened)
    ), "an entry with no closer was accepted — it permits the drift forever"
    self_closing = {("3.4.10", "3.4.6"): _DeclaredDesync("#15294", ("#15294",))}
    assert any(
        "CLOSING BUMP" in d
        for d in _pin_defects("3.4.10", "3.4.6", declared=self_closing, texts=opened)
    ), "an entry whose only 'closer' is the PR that opened the window was accepted"

    # The ref-syntax arms exist only to reject a malformed reference, so they are
    # fed one: unpinned, a `_ISSUE_REF` that matched anything would certify the
    # junk entries this arm was added to refuse.
    bad_open = {("3.4.10", "3.4.6"): _DeclaredDesync("15294", ("#15281",))}
    assert any(
        "NO OPENING PR" in d
        for d in _pin_defects("3.4.10", "3.4.6", declared=bad_open, texts=opened)
    ), "an `opened_by` that is not an `#N` ref was accepted"
    bad_close = {("3.4.10", "3.4.6"): _DeclaredDesync("#15294", ("soon",))}
    assert any(
        "NO CLOSING BUMP" in d
        for d in _pin_defects("3.4.10", "3.4.6", declared=bad_close, texts=opened)
    ), "a `closes` entry that is not an `#N` ref was accepted"

    # A second, stale pair is a permanent permission while the live window is open.
    stale_extra = {**live_entry, ("3.4.9", "3.4.6"): _DeclaredDesync("#1", ("#2",))}
    extra = _pin_defects("3.4.10", "3.4.6", declared=stale_extra, texts=opened)
    assert any("STALE _DECLARED_DESYNCS ENTRY" in d for d in extra), extra

    # Each keyed artifact is graded on its OWN: a loop that inspected only one of
    # them satisfies every assertion above, so the pair that differs per file is
    # the one that pins the loop.
    for missing, stale in ((CLIENT_PYPROJECT, DOCS_SPLIT), (DOCS_SPLIT, CLIENT_PYPROJECT)):
        half = {**opened, missing: closed[missing]}
        assert any(
            "MISSING STAGED-ROLLOUT WORDING" in d and str(missing) in d
            for d in _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=half)
        ), f"{missing} is not graded — the wording loop skipped it"
        half_closed = {**closed, stale: opened[stale]}
        assert any(
            "STALE STAGED-ROLLOUT WORDING" in d and str(stale) in d
            for d in _pin_defects("3.4.9", "3.4.9", declared={}, texts=half_closed)
        ), f"{stale} is not graded — the wording loop skipped it"

    # Both artifacts are graded against EVERY marker: the patterns were once keyed
    # one-per-artifact, so a close that rewrote the paragraph in the other file's
    # phrasing left a live window assertion ungraded.
    for wrong_file in (CLIENT_PYPROJECT, DOCS_SPLIT):
        for phrasing in (
            "at this commit the client is one patch AHEAD of the server",
            "- **Staged rollout — the state this doc WAS written against.**",
            "they are  one patch apart",
        ):
            spelled = {**closed, wrong_file: phrasing}
            assert any(
                "STALE STAGED-ROLLOUT WORDING" in d
                for d in _pin_defects("3.4.9", "3.4.9", declared={}, texts=spelled)
            ), f"{wrong_file} carrying {phrasing!r} was not graded"
    # ...and a correct RULE sentence is not a window statement: this must stay green.
    rule_sentence = {**closed, CLIENT_PYPROJECT: "# one can land a patch or a minor ahead of the other"}
    assert _pin_defects("3.4.10", "3.4.10", declared={}, texts=rule_sentence) == [], (
        "the widened marker reds on the RULE sentence, which stays true in both states"
    )
    # The OPEN window grades presence AND staleness: a literal that matches
    # NEITHER live pin is the number the hand-edits of a days-long window leave
    # behind, and a presence-only arm certified it clean for the whole window.
    extra_literal = {
        **opened,
        DOCS_SPLIT: opened[DOCS_SPLIT] + " (previously `fastmcp-slim[client]==3.4.9`)",
    }
    assert any(
        "STALE PAIR IN" in d
        for d in _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=extra_literal)
    ), "an open window accepted a literal that is neither side's live pin"
    # ...and the parity arms are CASE-insensitive like the wider scanner: a correct
    # pair spelled `FastMCP==3.4.6` is a TRUE sentence and must not red.
    for spelled_dist in ("FastMCP==3.4.6", "FASTMCP==3.4.6"):
        upper = {
            **opened,
            CLIENT_PYPROJECT: opened[CLIENT_PYPROJECT].replace("fastmcp==3.4.6", spelled_dist),
            DOCS_SPLIT: opened[DOCS_SPLIT].replace("fastmcp==3.4.6", spelled_dist),
        }
        assert _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=upper) == [], (
            f"a correct pair spelled `{spelled_dist}` was red — the parity scanner is "
            "case-sensitive while its wider sibling is not"
        )
    # The `==`-only refusal is what makes the comparison meaningful: with a range
    # accepted, `>=3.4.10` vs `>=3.4.10` would certify a parity that does not exist.
    ranged = tmp_path / "pyproject.toml"
    ranged.write_text('[project]\ndependencies = ["fastmcp>=3.4.10"]\n', encoding="utf-8")
    # ...but an EXACT suffixed pin is not a range: `==3.4.10.post1` / `==3.4.10+local`
    # are exact, and a grammar that refused them misdiagnosed a security-release pin
    # as a range (the acceptance grammar must agree with the scan grammar).
    for exact_suffixed in ("fastmcp==3.4.10.post1", "fastmcp==3.4.10+local"):
        exact = tmp_path / "exact.toml"
        exact.write_text(
            f'[project]\ndependencies = ["{exact_suffixed}"]\n', encoding="utf-8"
        )
        assert _exact_pin(exact, "fastmcp") == exact_suffixed.split("==")[1]
    with pytest.raises(AssertionError, match="EXACT"):
        _exact_pin(ranged, "fastmcp")

    # The PyPI-description scanner must match every literal form it has to refuse,
    # or narrowing it to one of them certifies the others clean.
    for sample in (
        "`fastmcp==3.4.6`",
        "`fastmcp-slim[client]==3.4.6`",
        "`fastmcp-slim[client,server]==3.4.6`",
        "`fastmcp == 3.4.6`",
        # A stale number in ANOTHER spelling is the same defect: this scan must not
        # be narrower than the `==`-only parity pattern, or a conflict resolution
        # that restores `>=3.4.6` reads as prose that states no version at all.
        "`fastmcp-slim[client]>=3.4.6`",
        "`fastmcp-slim~=3.4.6`",
        "`fastmcp-slim[client] === 3.4.6`",
        "pins `fastmcp-slim` at 3.4.6",
    ):
        assert _pypi_literal_defects(sample), (
            f"the PyPI-page scanner no longer matches {sample}, so narrowing it to "
            "one form certifies the others clean"
        )
    assert _pypi_literal_defects("both dists pin the same protocol dependency") == [], (
        "the PyPI-page scanner reds on prose that states the rule and no version"
    )

    # While the window is open the pair lives in prose, so a stale pair is a
    # finding — and this arm is injected like the others, or deleting it is free.
    stale_pair = {
        **opened,
        CLIENT_PYPROJECT: opened[CLIENT_PYPROJECT].replace(
            "this file 3.4.10", "this file 3.4.9"
        ),
    }
    assert any(
        "STALE PROSE PIN" in d
        for d in _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=stale_pair)
    ), "a prose pair that is not the live pair was accepted"
    # The prose number must be compared as a WHOLE version. A substring test read
    # `this file 3.4.100` and `this file 3.4.10rc1` as the live `3.4.10` and passed
    # them, in exactly the forms the literal scanner was built to catch.
    for near_miss in ("3.4.100", "3.4.10rc1", "3.4.10.post1"):
        near = {
            **opened,
            CLIENT_PYPROJECT: opened[CLIENT_PYPROJECT].replace(
                "this file 3.4.10", f"this file {near_miss}"
            ),
        }
        assert any(
            "STALE PROSE PIN" in d
            for d in _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=near)
        ), f"`this file {near_miss}` was accepted as the live `this file 3.4.10`"
    # ...and the stale prose must red in the CLOSED state too: deleting the window
    # wording with the entry does not delete this number, so the close can leave it.
    stale_closed = {**closed, CLIENT_PYPROJECT: "the rule, but (this file 3.4.6)"}
    assert any(
        "STALE PROSE PIN" in d
        for d in _pin_defects("3.4.10", "3.4.10", declared={}, texts=stale_closed)
    ), "a stale prose pin survived the close — nothing grades it once the pins are equal"
    # The phrase itself must not be matched case- and whitespace-exact: `This file
    # 3.4.6`, a double space or a tab is the same statement, and a case-sensitive
    # pattern certified every one of them clean in the state this arm grades.
    for spelling in (
        "This file 3.4.6",
        "this  file 3.4.6",
        "this file\t3.4.6",
        # These files spell literals in backticks, so the delimited form is the
        # natural one — a whitespace-only pattern missed it in BOTH directions (a
        # stale prose pin merged green, and a CORRECT one red).
        "this file `3.4.6`",
        'this file "3.4.6"',
    ):
        near_prose = {**closed, CLIENT_PYPROJECT: f"# the rule ({spelling})"}
        assert any(
            "STALE PROSE PIN" in d
            for d in _pin_defects("3.4.10", "3.4.10", declared={}, texts=near_prose)
        ), f"{spelling!r} was not read as a `this file <version>` statement"
    correct_prose = {**closed, CLIENT_PYPROJECT: "# the rule (this file `3.4.10`)"}
    assert _pin_defects("3.4.10", "3.4.10", declared={}, texts=correct_prose) == [], (
        "a CORRECT `this file `3.4.10`` was red by the prose arm"
    )
    # ...and a window marker left behind in a NEAR SYNONYM must red just as the
    # exact phrasing does, because a close naturally rewrites the tense/verb.
    for synonym in (
        {
            CLIENT_PYPROJECT: "# this commit the client is one patch AHEAD of the server",
        },
        {DOCS_SPLIT: "- **Staged rollout — the state this doc WAS written against.**"},
    ):
        texts = {**closed, **synonym}
        assert any(
            "STALE STAGED-ROLLOUT WORDING" in d
            for d in _pin_defects("3.4.9", "3.4.9", declared={}, texts=texts)
        ), f"a window marker in a near-synonym spelling was not graded: {synonym}"
    # ...and a pair literal left in the docs after the window closes is prose that
    # outlived its window (the docs declare no pin of their own).
    stale_docs = {**closed, DOCS_SPLIT: "it still pins `fastmcp==3.4.6` here"}
    assert any(
        "STALE PAIR IN" in d
        for d in _pin_defects("3.4.10", "3.4.10", declared={}, texts=stale_docs)
    ), "a version literal left in the closed-window docs was accepted"
    # ...including the PEP 440 spellings that a dots-only suffix grammar truncated
    # to the live version: `3.4.10_post1` / `3.4.10-dev1` / `3.4.10+local` are NOT
    # `3.4.10`, and reading them as equal certified exactly the stale pin.
    # Every PEP 440 spelling of a version that is NOT the bare live one must red:
    # `3.4.10-1` IS `3.4.10.post1`, `3.4.10_rc1` IS `3.4.10rc1`, `3.4.10-ALPHA1` IS
    # `3.4.10a1`. Two review cycles found four of these forms missing from a
    # hand-rolled grammar before it was replaced by `packaging.version`, so the
    # arm is asserted over the forms rather than over one of them.
    for alt_spelling in (
        "3.4.10_post1",
        "3.4.10-dev1",
        "3.4.10-1",
        "3.4.10-rc1",
        "3.4.10-alpha1",
        "3.4.10+local",
        "3.4.100",
        "3.4.10rc1",
        "3.4.10.post1+local",
    ):
        near_pin = {**closed, DOCS_SPLIT: f"it still pins `fastmcp=={alt_spelling}` here"}
        assert any(
            "STALE PAIR IN" in d
            for d in _pin_defects("3.4.10", "3.4.10", declared={}, texts=near_pin)
        ), f"`fastmcp=={alt_spelling}` was read as the reconciled `fastmcp==3.4.10`"
    # The closed-state arm must read the SAME scanner as the PyPI arm, or a stale
    # pin restated in another spelling (`>=`, `at`) grades green after the close.
    for other_form in (
        "it still pins `fastmcp-slim` at 3.4.6",
        "it still pins `fastmcp-slim` to 3.4.6",
        "`fastmcp-slim` version 3.4.6",
        "pins `fastmcp-slim` at v3.4.6",
        # Two STACKED connectors: the alternation must be repeatable, not applied once.
        "pins `fastmcp-slim` at version 3.4.6",
        "`fastmcp>=3.4.6`",
        "`fastmcp-slim~=3.4.6`",
    ):
        assert any(
            "STALE PAIR IN" in d
            for d in _pin_defects(
                "3.4.10", "3.4.10", declared={}, texts={**closed, DOCS_SPLIT: other_form}
            )
        ), f"a closed-window pin restated as {other_form!r} was not graded"
    # ...while a HISTORICAL citation (a release that predates the coupling) is true
    # and must stay clean: this arm grades restated PINS, not every number in prose.
    historical = {
        **closed,
        DOCS_SPLIT: "3.3.0, 3.4.6 and 3.4.10 each declare it at their own version",
    }
    assert _pin_defects("3.4.10", "3.4.10", declared={}, texts=historical) == [], (
        "the widened scan reds on a historical citation, which is true prose"
    )
    # ...but a historical citation in the BARE adjacency form (`fastmcp 3.3.0`) is
    # indistinguishable from a stale restated pin, so it reds FAIL-CLOSED — and the
    # remediation must offer the keep-and-move resolution rather than only "delete
    # it", which would tell a reader to destroy a true sentence.
    adjacency = {**closed, DOCS_SPLIT: "Since fastmcp 3.3.0 the meta-package split applies."}
    adjacency_defects = _pin_defects("3.4.10", "3.4.10", declared={}, texts=adjacency)
    assert any("STALE PAIR IN" in d for d in adjacency_defects), (
        "a bare `fastmcp <version>` adjacency — the spelling a stale pin and a "
        "historical citation share — was accepted"
    )
    assert any("KEPT" in d and "NUMBER-FIRST" in d for d in adjacency_defects), (
        f"the fail-closed red offers no way to keep a true historical citation: {adjacency_defects}"
    )
    # The RECORD is resolved the same way the state is: a declared window spelled in
    # another PEP 440 form is the SAME window, or a lane is told to record the pair it
    # already recorded.
    spelled_entry = {("3.4.10.post1", "3.4.6"): _DeclaredDesync("#15294", ("#15281", "#15283"))}
    spelled_pair = {
        **opened,
        CLIENT_PYPROJECT: opened[CLIENT_PYPROJECT].replace("3.4.10", "3.4.10-1"),
        DOCS_SPLIT: opened[DOCS_SPLIT].replace("3.4.10", "3.4.10-1"),
    }
    assert _pin_defects("3.4.10-1", "3.4.6", declared=spelled_entry, texts=spelled_pair) == [], (
        "a declared window keyed `3.4.10.post1` was not matched by a live `3.4.10-1` — "
        "one version, so one entry"
    )
    assert any(
        "UNDECLARED" in d
        for d in _pin_defects("3.4.9", "3.4.6", declared=spelled_entry, texts=spelled_pair)
    ), "the spelling-tolerant lookup accepted a pair that is genuinely undeclared"
    # The STATE decision goes through the same comparison: two spellings of ONE
    # version is not a divergence, or a lane is sent for an entry the DEAD check
    # can never retire.
    assert _pin_defects("3.4.10-1", "3.4.10.post1", declared={}, texts=closed) == [], (
        "`3.4.10-1` and `3.4.10.post1` are one version, but the guard called it a "
        "divergence"
    )
    assert any(
        "UNDECLARED" in d
        for d in _pin_defects("3.4.10", "3.4.6", declared={}, texts=closed)
    ), "the state decision fell through to the clean branch for a real divergence"
    assert any(
        "STALE PROSE PIN" in d
        for d in _pin_defects(
            "3.4.10", "3.4.10", declared={}, texts={**closed, CLIENT_PYPROJECT: "(this file 3.4.10-rc1)"}
        )
    ), "the prose arm read `this file 3.4.10-rc1` as the live `3.4.10`"
    # ...and in the client file, whose marker and numbers share one sentence:
    # clearing the STALE-WORDING red by rewording the phrase must not launder them.
    stale_client = {
        **closed,
        CLIENT_PYPROJECT: (
            "# client leads (this file 3.4.10, the root `fastmcp==3.4.6`)\n"
            'dependencies = ["fastmcp-slim[client]==3.4.10"]'
        ),
    }
    assert any(
        "STALE PAIR IN" in d
        for d in _pin_defects("3.4.10", "3.4.10", declared={}, texts=stale_client)
    ), "a version literal left in the client comment after the window closed was accepted"
    # A lowercase/uppercase variant of the clause is the same clause: prose casing
    # is not fixed, and the reds themselves quote the lowercase form.
    lower = {**closed, CLIENT_PYPROJECT: "# at this commit they are one patch apart"}
    assert any(
        "STALE STAGED-ROLLOUT WORDING" in d
        for d in _pin_defects("3.4.10", "3.4.10", declared={}, texts=lower)
    ), "a lowercased closed-window clause was accepted"
    spaced_ok = {
        **opened,
        DOCS_SPLIT: opened[DOCS_SPLIT].replace(
            "`fastmcp-slim[client]==3.4.10`", "`fastmcp-slim[client] == 3.4.10`"
        ).replace("`fastmcp==3.4.6`", "`fastmcp == 3.4.6`"),
    }
    assert _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=spaced_ok) == [], (
        "a correctly-respaced pair was refused while the matcher accepts that spacing"
    )
    # The version is compared WHOLE: a suffix or a longer patch is a different
    # version, and a pattern that stopped at the digits certified it equal.
    for wrong in ("`fastmcp-slim[client]==3.4.100`", "`fastmcp-slim[client]==3.4.10rc1`"):
        prefix = {
            **opened,
            DOCS_SPLIT: opened[DOCS_SPLIT].replace(
                "`fastmcp-slim[client]==3.4.10`", wrong
            ),
        }
        assert any(
            "WINDOW PAIR NOT STATED" in d
            for d in _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=prefix)
        ), f"{wrong} satisfied the live literal — versions are compared by prefix"
        closed_prefix = {**closed, DOCS_SPLIT: f"the client pins {wrong}"}
        assert any(
            "STALE PAIR IN" in d
            for d in _pin_defects("3.4.10", "3.4.10", declared={}, texts=closed_prefix)
        ), f"{wrong} was read as the reconciled 3.4.10 after the window closed"
    # ...while a sentence-final stop after the literal is prose, not a suffix.
    full_stop = {
        **opened,
        DOCS_SPLIT: (
            "- **Staged rollout — the state this doc is written against.** "
            "The client pins `fastmcp-slim[client]==3.4.10`. "
            "The root pins `fastmcp==3.4.6`."
        ),
    }
    assert _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=full_stop) == [], (
        "a literal followed by a sentence full stop was refused"
    )
    # A whitespace-spaced pin is the same literal to PEP 508 and must be seen.
    spaced = {**closed, DOCS_SPLIT: "the server pins `fastmcp == 3.4.6`"}
    assert any(
        "STALE PAIR IN" in d
        for d in _pin_defects("3.4.10", "3.4.10", declared={}, texts=spaced)
    ), "a whitespace-spaced pin literal was not seen"
    # An injected `texts` covering one artifact must red as UNGRADED, not raise.
    partial = {CLIENT_PYPROJECT: opened[CLIENT_PYPROJECT]}
    assert any(
        "UNGRADED ARTIFACT" in d
        for d in _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=partial)
    ), "a partially injected texts mapping graded clean instead of reding"

    # A literal AT the reconciled version is the CORRECT post-close §4 (the
    # partner bumps write exactly this), so it must pass; a number that is not the
    # reconciled one must not.
    reconciled = {
        **closed,
        DOCS_SPLIT: "the client's `fastmcp-slim[client]==3.4.10` and the server's `fastmcp==3.4.10`",
    }
    assert _pin_defects("3.4.10", "3.4.10", declared={}, texts=reconciled) == [], (
        "a correct reconciled §4 was refused — the closed-state arm is over-strict"
    )
    # A MINOR one-sided window is the same window at a different level; a marker
    # hard-coded to "patch" would refuse the only correct sentence.
    minor = {
        CLIENT_PYPROJECT: "they are one minor APART (this file 3.5.0, the root `fastmcp==3.4.6`)",
        DOCS_SPLIT: "the state this doc is written against `fastmcp-slim[client]==3.5.0` / `fastmcp==3.4.6`",
    }
    assert _pin_defects(
        "3.5.0", "3.4.6", declared={("3.5.0", "3.4.6"): _DeclaredDesync("#1", ("#2",))}, texts=minor
    ) == [], "a one-sided MINOR window was refused — the marker hard-codes 'patch'"

    # A duplicated declaration must red rather than grade its first line.
    duplicated = tmp_path / "pyproject.toml"
    duplicated.write_text(
        '[project]\ndependencies = ["fastmcp==3.4.6", "fastmcp==3.4.10"]\n',
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="declares 2"):
        _exact_pin(duplicated, "fastmcp")

    # A reconciled pair leaves its entry dead, and the stale sentence goes with it.
    dead = _pin_defects("3.4.10", "3.4.10", declared=live_entry, texts=closed)
    assert any("DEAD" in d for d in dead), dead
    stale_prose = _pin_defects("3.4.10", "3.4.10", declared={}, texts=opened)
    assert any("STALE STAGED-ROLLOUT WORDING" in d for d in stale_prose), stale_prose
    missing_prose = _pin_defects("3.4.10", "3.4.6", declared=live_entry, texts=closed)
    assert any("MISSING STAGED-ROLLOUT WORDING" in d for d in missing_prose), missing_prose
