"""#15251: the security baseline's two load-bearing claims, pinned as BEHAVIOUR.

`.github/workflows/security.yml` carries ~40 lines of executable shell whose whole purpose is to
stop a *green scan that looked at nothing*, and `pyproject.toml` carries a band of 22 `S` (bandit)
ids whose whole purpose is to fire the day the guarded construct reappears. Both were **claims in
a PR body**, not assertions in the tree: `rg -n 'security\\.yml|gitleaks' tests/ tools/ config/`
returned only the `UNFILTERED_PUSH_OK` exemption datum, so deleting the refusal block or
neutralising a rule id left the suite fully green (#15287 review, finding F2).

TWO behaviours, so TWO tests (the #15256 granularity rule: one test per functionality, at the
largest sensible grain — the input table below is one behaviour's cases, not one test per case).

1. **The scan step's verdict is honest about what it scanned.** The step's own `run:` body is read
   out of the workflow and EXECUTED under `bash -euo pipefail` in a throwaway git repo with a stub
   `gitleaks` on `PATH`, because a substring assertion stays green with
   `if [ "$scanned" -lt 1 ]; then` changed to `if false; then` — the exact mutation that re-opens
   the false PASS. The stub reproduces gitleaks 8.30.1's measured shape (an unusable endpoint and
   an empty range both exit 0 with `0 commits scanned`), and the assertion is on the STEP's exit
   code, message and the range it handed to gitleaks.

2. **The `S` band is a live guard.** Each selected id must exist in the installed ruff, not be
   preview-gated or removed (ruff then prints "Selection `Sxxx` has no effect because preview is
   not enabled" — a gate that lies, the `#10423` shape the config refuses for `S403`), and fire on
   a planted violation. `_RULE_PROBES` is compared to the config's own id set BOTH ways, so adding
   an id without a probe is red rather than silently unguarded.

Hermetic: no network, no database, no lane — `git`, `bash` and `ruff`.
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

#: The step in `jobs.secrets.steps` that carries the anti-false-PASS logic. Located by NAME (not
#: index) so reordering the job's steps cannot silently retarget the guard.
SCAN_STEP = "Scan the change range"

#: A first push sends an all-zero `before`; the workflow treats it as "no usable range".
_ZERO_SHA = "0" * 40


def _ruff_binary() -> str:
    """The ruff the `agent-infra-ci / lint` leg runs, or a skip — same resolution as
    `tests/test_ci_new_failure_gate.py`: the tree's own binary is what the config is graded by."""
    pinned = REPO / ".venv" / "bin" / "ruff"
    if pinned.exists():
        return str(pinned)
    found = shutil.which("ruff")
    if not found:
        pytest.skip("ruff is not installed in this environment")
    return found


# ── harness: the workflow's own scan step, a throwaway repo, a stub gitleaks ──────────────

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


def _scan_run_body() -> str:
    """The `run:` body of the scan step, exactly as GitHub would hand it to bash."""
    steps = yaml.safe_load(SECURITY_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["secrets"]["steps"]
    matching = [step for step in steps if step.get("name") == SCAN_STEP]
    assert len(matching) == 1, f"expected exactly one {SCAN_STEP!r} step, found {len(matching)}"
    body = matching[0].get("run")
    assert isinstance(body, str) and body.strip(), f"{SCAN_STEP!r} has no run body"
    return body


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

    Returns (process, stub-gitleaks argv lines, first commit sha, head commit sha) so a case can
    assert the exact range the step built. `same_range` collapses both endpoints onto one commit —
    the empty range a moved/rewritten base produces.
    """
    repo = tmp_path / "repo"
    first, second = _two_commit_repo(repo)
    base = second if same_range else (base or first)
    head = second if same_range else (head or second)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gitleaks"
    stub.write_text(_GITLEAKS_STUB, encoding="utf-8")
    stub.chmod(0o755)
    argv_log = tmp_path / "gitleaks.argv"

    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _scan_run_body()],
        cwd=repo,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "EVENT_NAME": event,
            "PR_BASE": base,
            "PR_HEAD": head,
            "PUSH_BEFORE": before,
            "SHA": head,
            "STUB_OUTPUT": stub_output,
            "STUB_RC": str(stub_rc),
            "STUB_ARGV": str(argv_log),
        },
    )
    argv = argv_log.read_text(encoding="utf-8").splitlines() if argv_log.exists() else []
    return proc, argv, first, second


#: One behaviour — "the step's verdict says nothing more than what it actually scanned" — over the
#: inputs that distinguish an honest verdict from a green scan of nothing. `expect_rc` is 0 or
#: NONZERO (the workflow's refusals are all `exit 1`; the exact code is not the contract).
_SCAN_CASES = [
    pytest.param(
        dict(event="pull_request"),
        dict(
            fails=False,
            output=("holds 1 commit(s)", "gitleaks examined 2 commit fragment(s)"),
            gitleaks_ran=True,
            range_="change",
        ),
        id="valid-pr-range-passes",
    ),
    # THE FALSE PASS: measured on gitleaks 8.30.1, an empty range exits 0 with "0 commits
    # scanned". Mutation pinned: dropping the `git rev-list --count` arm turns this green.
    pytest.param(
        dict(event="pull_request", same_range=True, stub_output="0 commits scanned.\nno leaks found\n"),
        dict(fails=True, output=("resolves to 0 commits",), gitleaks_ran=False, range_=None),
        id="empty-range-refused",
    ),
    # THE MIRROR-IMAGE FAILURE, and the one that got this step wrong once: gitleaks counts
    # commit FRAGMENTS, not commits, so a delete-only / rename-only / binary-only change
    # honestly reports "0 commits scanned" over a range that holds commits. Gating on that
    # number false-REDS an honest PR. Mutation pinned: using `scanned` as the emptiness test
    # turns this red.
    pytest.param(
        dict(event="pull_request", stub_output="0 commits scanned.\nno leaks found\n"),
        dict(fails=False, output=("gitleaks examined 0 commit fragment(s)",), gitleaks_ran=True, range_="change"),
        id="fragmentless-commit-is-not-an-empty-range",
    ),
    # A force-pushed-away `before`/`base.sha` is not in the clone. Mutation pinned: deleting the
    # `rev-parse --verify` loop lets gitleaks run on a range whose end does not exist.
    pytest.param(
        dict(event="pull_request", base="1" * 40, head="2" * 40, stub_output="0 commits scanned.\n"),
        dict(fails=True, output=("is not in this clone",), gitleaks_ran=False, range_=None),
        id="unresolvable-endpoint-refused",
    ),
    pytest.param(
        dict(event="pull_request", stub_output="no leaks found\n"),
        dict(fails=True, output=("did not run",), gitleaks_ran=True, range_=None),
        id="missing-commit-count-refused",
    ),
    # gitleaks' own rc is propagated: the guard must not swallow a real finding.
    pytest.param(
        dict(
            event="pull_request",
            stub_output="1 commits scanned.\nleaks found\n",
            stub_rc=1,
        ),
        dict(fails=True, output=(), gitleaks_ran=True, range_=None),
        id="reported-leak-fails",
    ),
    # The all-zero `before` falls back to the tip, spelled `-1 <sha>` so a root commit cannot
    # make the range unparseable.
    pytest.param(
        dict(event="push", before=_ZERO_SHA, stub_output="1 commits scanned.\n"),
        dict(fails=False, output=(), gitleaks_ran=True, range_="tip"),
        id="first-push-scans-tip-commit",
    ),
]


@pytest.mark.parametrize(("case", "expect"), _SCAN_CASES)
def test_the_scan_step_reports_only_what_it_actually_scanned(
    tmp_path: Path, case: dict, expect: dict
) -> None:
    """The step's exit code, message and scanned range are graded for every input that
    distinguishes an honest verdict from a green scan that looked at nothing."""
    proc, argv, first, second = _run_scan(tmp_path, **case)
    combined = f"{proc.stdout}\n{proc.stderr}"

    assert (proc.returncode == 0) is not expect["fails"], combined
    for fragment in expect["output"]:
        assert fragment in combined, f"expected {fragment!r} in:\n{combined}"
    assert bool(argv) is expect["gitleaks_ran"], f"gitleaks invocation mismatch: {argv}"
    if expect["gitleaks_ran"]:
        assert len(argv) == 1, argv
        assert " git " in f" {argv[0]} ", argv[0]
    if expect["range_"] == "change":
        # The CHANGE range, not a full history.
        assert f"--log-opts={first}..{second}" in argv[0], argv[0]
    elif expect["range_"] == "tip":
        assert f"--log-opts=-1 {second}" in argv[0], argv[0]


# ── the `S` band: every selected id exists, is live, and fires ────────────────────────────

#: A planted violation per selected id: the rule's OWN documented bad example (or the minimal
#: call shape its checker keys on), self-contained so no dependency must be installed — ruff
#: matches these on the AST, not on an import it resolves.
_RULE_PROBES: dict[str, str] = {
    # RCE / unsafe deserialisation.
    "S301": "import pickle\n\npickle.loads(b'')\n",
    "S302": "import marshal\n\nmarshal.loads(b'')\n",
    # Archive extraction and shell execution.
    "S202": "import tarfile\n\ntarfile.open('a.tar').extractall()\n",
    # S602 is THE `subprocess(..., shell=True)` check; S604 is a different rule that fires only
    # on a NON-subprocess call carrying `shell=True` (hence the fake module below). An earlier
    # revision of the band selected S604 while claiming to gate shell injection and did not.
    "S602": "import subprocess\n\nsubprocess.run('ls', shell=True)\n",
    "S604": "import my_custom_subprocess\n\nmy_custom_subprocess.run('ls', shell=True)\n",
    "S605": "import os\n\nos.system('ls')\n",
    "S606": "import os\n\nos.spawnlp(os.P_NOWAIT, '/bin/mycmd', 'mycmd', 'x')\n",
    "S609": "import subprocess\n\nsubprocess.run('chmod 777 /tmp/*', shell=True)\n",
    "S601": "import paramiko\n\nparamiko.exec_command('ls')\n",
    # TLS and transport: "we turned verification off".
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
        "Cipher(algorithms.ARC4(b'key'), modes.ECB(b'iv'))\n"
    ),
    # Web rendering (the hosted dashboard and the docs surfaces).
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


def test_every_selected_security_id_is_a_live_guard(tmp_path: Path) -> None:
    """The band's whole claim is "each id is a regression guard, not a backlog": every selected
    id must be probed, exist in the installed ruff, not be preview-gated/removed, and fire on its
    planted violation.

    The probe map and the config are compared BOTH ways: an id added to `select` without a probe
    is red (unguarded), and a probe left behind by a removed id is red too (rot). All three
    failure modes are aggregated into one assertion so the message names every offending id.
    """
    selected = _selected_security_ids()
    assert selected, "no `S` ids selected — the security band was removed wholesale"
    assert set(_RULE_PROBES) == set(selected), (
        f"probe map and pyproject `select` disagree: "
        f"unprobed={sorted(set(selected) - set(_RULE_PROBES))} "
        f"stale-probes={sorted(set(_RULE_PROBES) - set(selected))}"
    )

    ruff = _ruff_binary()
    failures: list[str] = []
    for rule in sorted(_RULE_PROBES):
        meta = subprocess.run(
            [ruff, "rule", rule, "--output-format", "json"], capture_output=True, text=True
        )
        if meta.returncode != 0:
            failures.append(f"{rule}: ruff does not know this rule — {meta.stderr.strip()}")
            continue
        info = json.loads(meta.stdout)
        status = info.get("status") or {}
        if info.get("preview") or "Preview" in status or "Removed" in status:
            failures.append(f"{rule}: cannot fire — status={status!r} preview={info.get('preview')!r}")

        probe = tmp_path / f"{rule.lower()}_probe.py"
        probe.write_text(_RULE_PROBES[rule], encoding="utf-8")
        check = subprocess.run(
            [
                ruff, "check", "--isolated", "--no-cache", "--output-format", "json",
                "--select", rule, str(probe),
            ],
            capture_output=True,
            text=True,
        )
        fired = [f for f in json.loads(check.stdout or "[]") if f.get("code") == rule]
        if not fired:
            failures.append(f"{rule}: planted violation not detected (rc={check.returncode})")
        if "has no effect" in check.stderr:
            failures.append(f"{rule}: selection has no effect — {check.stderr.strip()}")
    assert not failures, "the `S` band is not a live guard:\n" + "\n".join(failures)
