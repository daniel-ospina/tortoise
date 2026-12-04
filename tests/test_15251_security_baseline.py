"""#15251: the two load-bearing claims of the security baseline, pinned as BEHAVIOUR.

`.github/workflows/security.yml` carries ~40 lines of executable shell whose whole purpose is
to stop a *green scan that looked at nothing*, and `pyproject.toml` carries a band of 21
`S` (bandit) ids whose whole purpose is to fire the day the guarded construct reappears.
Both were **claims in a PR body**, not assertions in the tree: `rg -n 'security\\.yml|gitleaks'
tests/ tools/ config/` returned only the `UNFILTERED_PUSH_OK` exemption datum, so deleting the
refusal block or neutralising a rule id left the suite fully green (#15287 review, finding F2).

The two halves are different KINDS of claim, so they are pinned differently.

1. **The scan step is EXECUTED, not grepped.** The step's own `run:` body is read out of the
   workflow and run under `bash -euo pipefail` in a throwaway git repo, with a stub `gitleaks`
   on `PATH`. That is the only way to pin what the step *does* rather than what it *says*: a
   substring assertion would stay green with `if [ "$scanned" -lt 1 ]; then` changed to
   `if false; then`, which is the exact mutation that re-opens the false PASS. Every case below
   is a measured gitleaks 8.30.1 behaviour quoted from the workflow header (an unusable endpoint
   and an empty range both exit 0 with `0 commits scanned`), so the stub reproduces the
   artifact's reported shape, and the assertion is on the STEP's exit code and message.

2. **The `S` band is probed, one id at a time.** Each selected `S` id must still (a) exist in the
   installed ruff, (b) not be preview-gated or removed — ruff then prints
   "Selection `Sxxx` has no effect because preview is not enabled" and the id is a gate that
   lies, the `#10423` shape the config refuses for `S403` — and (c) actually FIRE on a planted
   violation. `_RULE_PROBES` is keyed by id and compared to the config's own id set, so adding an
   id to `select` without a probe is red, not silently unguarded.

Hermetic: no network, no database, no lane — `git`, `bash` and `ruff`, all already required by
members of this suite.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SECURITY_WORKFLOW = REPO / ".github" / "workflows" / "security.yml"
PYPROJECT = REPO / "pyproject.toml"

#: The step name in `jobs.secrets.steps` that carries the anti-false-PASS logic. Located by
#: NAME (not index) so reordering the job's steps cannot silently retarget the guard.
SCAN_STEP = "Scan the change range"

#: The all-zero `github.event.before` a first push sends — the workflow treats it as "no
#: usable range" and falls back to the tip commit.
_SENTINELS = {"zero": "0" * 40}


def _ruff_binary() -> str:
    """The ruff binary the `agent-infra-ci / lint` leg runs, or a skip (same resolution as
    `tests/test_ci_new_failure_gate.py` — the tree's config is what these ids are graded
    against, so the tree's own interpreter must be preferred over a stray `PATH` one)."""
    pinned = REPO / ".venv" / "bin" / "ruff"
    if pinned.exists():
        return str(pinned)
    found = shutil.which("ruff")
    if not found:
        pytest.skip("ruff is not installed in this environment")
    return found


# ── the workflow, read as its steps ───────────────────────────────────────────────────────


def _workflow() -> dict:
    return yaml.safe_load(SECURITY_WORKFLOW.read_text(encoding="utf-8"))


def _scan_run_body() -> str:
    """The `run:` body of the scan step, exactly as GitHub would hand it to bash."""
    steps = _workflow()["jobs"]["secrets"]["steps"]
    matching = [step for step in steps if step.get("name") == SCAN_STEP]
    assert len(matching) == 1, f"expected exactly one {SCAN_STEP!r} step, found {len(matching)}"
    body = matching[0].get("run")
    assert isinstance(body, str) and body.strip(), f"{SCAN_STEP!r} has no run body"
    return body


# ── harness: a throwaway repo + a stub gitleaks that reports what we tell it ──────────────

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "pin",
    "GIT_AUTHOR_EMAIL": "pin@example.invalid",
    "GIT_COMMITTER_NAME": "pin",
    "GIT_COMMITTER_EMAIL": "pin@example.invalid",
}

#: A stub gitleaks: prints the caller-supplied summary (the ONLY channel the workflow parses),
#: records its argv, then exits with the caller-supplied code.
_GITLEAKS_STUB = """#!/usr/bin/env bash
printf '%s' "${STUB_OUTPUT}"
printf '%s\\n' "$*" >> "${STUB_ARGV}"
exit "${STUB_RC:-0}"
"""


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, env={**os.environ, **_GIT_ENV}
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout.strip()


def _two_commit_repo(path: Path) -> tuple[str, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-qm", "one")
    first = _git(path, "rev-parse", "HEAD")
    (path / "b.txt").write_text("b\n", encoding="utf-8")
    _git(path, "add", "b.txt")
    _git(path, "commit", "-qm", "two")
    return first, _git(path, "rev-parse", "HEAD")


def _run_scan(
    tmp_path: Path,
    *,
    event: str,
    base: str = "",
    head: str = "",
    before: str = "",
    same_range: bool = False,
    stub_output: str = "2 commits scanned.\nno leaks found\n",
    stub_rc: int = 0,
) -> tuple[subprocess.CompletedProcess[str], list[str], str, str]:
    """Run the workflow's own scan step.

    Returns (process, stub-gitleaks argv lines, first commit sha, head commit sha) — the shas
    are the throwaway repo's own, so a case can assert the exact range the step built.
    `same_range` collapses base and head onto one commit, which is the empty range a moved base
    produces.
    """
    repo = tmp_path / "repo"
    first, second = _two_commit_repo(repo)
    base = second if same_range else (base or first)
    head = second if same_range else (head or second)
    sha = head

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gitleaks"
    stub.write_text(_GITLEAKS_STUB, encoding="utf-8")
    stub.chmod(0o755)
    argv_log = tmp_path / "gitleaks.argv"

    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "EVENT_NAME": event,
        "PR_BASE": base,
        "PR_HEAD": head,
        "PUSH_BEFORE": before,
        "SHA": sha,
        "STUB_OUTPUT": stub_output,
        "STUB_RC": str(stub_rc),
        "STUB_ARGV": str(argv_log),
    }
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _scan_run_body()],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
    )
    argv = argv_log.read_text(encoding="utf-8").splitlines() if argv_log.exists() else []
    return proc, argv, first, second


def _combined(proc: subprocess.CompletedProcess[str]) -> str:
    return f"{proc.stdout}\n{proc.stderr}"


# ── 1. the false-PASS guard, executed ─────────────────────────────────────────────────────


def test_a_valid_range_scans_the_change_and_passes(tmp_path: Path) -> None:
    """The happy path: both endpoints resolve, gitleaks reports commits, rc 0 — and the
    range handed to gitleaks is the CHANGE RANGE (`base..head`), not a full history."""
    proc, argv, first, second = _run_scan(tmp_path, event="pull_request")
    assert proc.returncode == 0, _combined(proc)
    assert "scanned 2 commit(s)" in proc.stdout
    assert len(argv) == 1, argv
    assert " git " in f" {argv[0]} ", argv[0]
    # The range is the CHANGE range, not a full history: `--log-opts=<base>..<head>`.
    assert f"--log-opts={first}..{second}" in argv[0], argv[0]


def test_an_empty_range_is_a_failure_not_a_green(tmp_path: Path) -> None:
    """THE FALSE PASS. Measured on gitleaks 8.30.1: an empty range exits 0 with
    `0 commits scanned` — a force-pushed-away base or a base that moved would therefore
    produce a GREEN gate that looked at nothing. The step must refuse it.

    Mutation this pins: replacing `if [ "$scanned" -lt 1 ]; then` with `if false; then`
    leaves every substring assertion in this file green and turns this case into rc 0.
    """
    proc, argv, _, _ = _run_scan(
        tmp_path,
        event="pull_request",
        same_range=True,
        stub_output="0 commits scanned.\nno leaks found\n",
    )
    assert proc.returncode != 0, f"an empty scan was accepted:\n{_combined(proc)}"
    assert "scanned 0 commits" in _combined(proc), _combined(proc)
    assert len(argv) == 1, "gitleaks should still have run before the count was judged"


def test_an_unresolvable_endpoint_fails_before_gitleaks_runs(tmp_path: Path) -> None:
    """A force-pushed-away `before` / `base.sha` is not in the clone. The step must refuse
    on the endpoint itself — and must not invoke gitleaks at all, because a scan of a
    range whose end does not exist is precisely the "looked at nothing" artifact."""
    proc, argv, _, _ = _run_scan(
        tmp_path, event="pull_request", base="1" * 40, head="2" * 40
    )
    assert proc.returncode != 0, _combined(proc)
    assert "is not in this clone" in _combined(proc), _combined(proc)
    assert argv == [], f"gitleaks ran despite an unresolvable endpoint: {argv}"


def test_a_scan_with_no_commit_count_is_a_failure(tmp_path: Path) -> None:
    """No count line means the summary format changed or the scan never ran — neither is
    evidence of a clean tree, so it is refused rather than parsed as zero."""
    proc, _, _, _ = _run_scan(tmp_path, event="pull_request", stub_output="no leaks found\n")
    assert proc.returncode != 0, _combined(proc)
    assert "did not run" in _combined(proc), _combined(proc)


def test_a_reported_leak_fails_the_step(tmp_path: Path) -> None:
    """gitleaks' own exit code is propagated: the guard must not swallow a real finding."""
    proc, _, _, _ = _run_scan(
        tmp_path,
        event="pull_request",
        stub_output="1 commits scanned.\nleaks found\n",
        stub_rc=1,
    )
    assert proc.returncode != 0, _combined(proc)


def test_a_first_push_scans_the_tip_commit(tmp_path: Path) -> None:
    """The sentinel `before` (a first push / manual dispatch) must fall back to the tip,
    spelled `-1 <sha>` so a root commit cannot make the range unparseable."""
    proc, argv, _, second = _run_scan(
        tmp_path,
        event="push",
        before=_SENTINELS["zero"],
        stub_output="1 commits scanned.\n",
    )
    assert proc.returncode == 0, _combined(proc)
    assert len(argv) == 1, argv
    assert f"--log-opts=-1 {second}" in argv[0], argv[0]


# ── 2. the `S` band: every selected id exists, is live, and fires ─────────────────────────

#: A planted violation per selected id. Each snippet is the rule's OWN documented bad example
#: (or the minimal call shape its checker keys on), kept self-contained so the probe needs no
#: dependency to be installed — ruff matches these on the AST, not on an import it resolves.
_RULE_PROBES: dict[str, str] = {
    # RCE / unsafe deserialisation.
    "S301": "import pickle\n\npickle.loads(b'')\n",
    "S302": "import marshal\n\nmarshal.loads(b'')\n",
    # Archive extraction and shell execution.
    "S202": "import tarfile\n\ntarfile.open('a.tar').extractall()\n",
    "S604": "import my_custom_subprocess\n\nmy_custom_subprocess.run('ls', shell=True)\n",
    "S605": "import os\n\nos.system('ls')\n",
    "S606": "import os\n\nos.spawnlp(os.P_NOWAIT, '/bin/mycmd', 'mycmd', 'x')\n",
    "S609": "import subprocess\n\nsubprocess.run('chmod 777 /tmp/*', shell=True)\n",
    "S601": "import paramiko\n\nparamiko.exec_command('ls')\n",
    # TLS and transport.
    "S113": "import requests\n\nrequests.get('http://example.com')\n",
    "S323": "import ssl\n\nssl._create_unverified_context()\n",
    "S501": "import requests\n\nrequests.get('http://example.com', verify=False)\n",
    "S502": "import ssl\n\nssl.wrap_socket(ssl.SSLSocket(), ssl_version=ssl.PROTOCOL_SSLv3)\n",
    "S504": "import ssl\n\nssl.wrap_socket(ssl.SSLSocket())\n",
    "S505": (
        "from cryptography.hazmat.primitives.asymmetric import rsa\n\n"
        "rsa.generate_private_key(public_exponent=65537, key_size=1024)\n"
    ),
    "S507": (
        "from paramiko import client\n\n"
        "ssh_client = client.SSHClient()\n"
        "ssh_client.set_missing_host_key_policy(client.AutoAddPolicy)\n"
    ),
    # Cryptography: algorithm choices that are wrong by construction.
    "S303": "from Crypto.Hash import MD5\n\nMD5.new()\n",
    "S304": "from Crypto.Cipher import DES\n\nDES.new(b'12345678')\n",
    "S305": (
        "from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes\n\n"
        "cipher = Cipher(algorithms.ARC4(b'key'), modes.ECB(b'iv'))\n"
    ),
    # Web rendering.
    "S308": (
        "from django.utils.safestring import mark_safe\n\n"
        "def render(username):\n"
        "    return mark_safe(f'<i>{username}</i>')\n"
    ),
    "S701": "import jinja2\n\njinja2.Environment(autoescape=False)\n",
    "S704": (
        "from markupsafe import Markup\n\n"
        "content = '<script>alert(1)</script>'\n"
        "html = Markup(f'<b>{content}</b>')\n"
    ),
}


def _selected_security_ids() -> list[str]:
    with PYPROJECT.open("rb") as fh:
        select = tomllib.load(fh)["tool"]["ruff"]["lint"]["select"]
    return [rule for rule in select if rule.startswith("S") and rule[1:].isdigit()]


def test_every_selected_security_id_has_a_planted_violation() -> None:
    """The probe map and the config are compared BOTH ways.

    Without this, adding an id to `select` is unguarded (no probe) and leaving a probe for a
    removed id rots the file — either direction makes the band's coverage a claim again.
    """
    selected = _selected_security_ids()
    assert selected, "no `S` ids selected — the security band was removed wholesale"
    assert set(_RULE_PROBES) == set(selected), (
        f"probe map and pyproject `select` disagree: "
        f"unprobed={sorted(set(selected) - set(_RULE_PROBES))} "
        f"stale-probes={sorted(set(_RULE_PROBES) - set(selected))}"
    )


def test_every_selected_security_id_fires_on_its_planted_violation(tmp_path: Path) -> None:
    """Each id is a LIVE guard: it must red a file that carries the construct it names.

    Two failure modes, both invisible to a config-text pin: an id ruff no longer knows (a bump
    removed it) and an id that cannot fire (preview-gated — ruff prints
    "Selection `Sxxx` has no effect because preview is not enabled" and the gate lies). The
    warning is asserted on its own because a rule can fire under `--select` while the tree's
    configuration silently disables it.
    """
    ruff = _ruff_binary()
    failures: list[str] = []
    for rule, source in sorted(_RULE_PROBES.items()):
        probe = tmp_path / f"{rule.lower()}_probe.py"
        probe.write_text(source, encoding="utf-8")
        proc = subprocess.run(
            [ruff, "check", "--isolated", "--no-cache", "--output-format", "json",
             "--select", rule, str(probe)],
            capture_output=True,
            text=True,
        )
        findings = json.loads(proc.stdout or "[]")
        fired = [f for f in findings if f.get("code") == rule]
        if not fired:
            failures.append(f"{rule}: did not fire (rc={proc.returncode}, stdout={proc.stdout!r})")
        if "has no effect" in proc.stderr:
            failures.append(f"{rule}: selection has no effect — {proc.stderr.strip()}")
    assert not failures, "planted violations were not detected:\n" + "\n".join(failures)


def test_no_selected_security_id_is_preview_gated_or_removed() -> None:
    """The `S403` shape, for every id: ruff gates it behind `preview`, so selecting it changes
    nothing and the "guard" is a rule that cannot fire.

    `pyproject.toml` records that reason for `S403` and for `S201`/`S702` (libraries absent from
    `uv.lock`); this case makes the rule general instead of a comment a later edit can contradict.
    """
    ruff = _ruff_binary()
    dead: list[str] = []
    for rule in sorted(_RULE_PROBES):
        proc = subprocess.run(
            [ruff, "rule", rule, "--output-format", "json"], capture_output=True, text=True
        )
        assert proc.returncode == 0, f"{rule}: ruff does not know this rule — {proc.stderr.strip()}"
        meta = json.loads(proc.stdout)
        status = meta.get("status") or {}
        if meta.get("preview") or "Preview" in status or "Removed" in status:
            dead.append(f"{rule}: status={status!r} preview={meta.get('preview')!r}")
    assert not dead, "selected ids that can never fire:\n" + "\n".join(dead)
