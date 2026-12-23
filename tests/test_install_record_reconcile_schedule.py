"""Hermetic tests for ``tools/install-record-reconcile-schedule.sh`` (#9276).

The installer writes a schedule a *real* run would point at the live user agent
-- ``launchctl`` addresses the domain **by uid**, not by ``$HOME`` -- so a
throwaway ``HOME``/``AGENTS_DIR`` is NOT a sandbox. These tests therefore NEVER
execute the real install path: they render into a throwaway sandbox with
``uname``, ``launchctl``, ``plutil`` and ``crontab`` stubbed on ``PATH``, and
assert the script's own decisions -- the refusals, the rendered schedule, the
fixed-string cron replacement, and that ``--dry-run`` truly writes nothing.

The installer is the missing trigger for ``python -m tortoise record-reconcile``
(#9189 / #9196): the reconciler is read-only and correct, but nothing ran it on
a timer, so truth<->cache divergence was observed only when a human typed the
command. What these tests pin is that the scheduled run names the cache graph
EXPLICITLY, points at the checkout's interpreter, keeps the record DSN out of
argv and out of ``--dry-run``/``--status`` output, and logs to the documented
destination.

Each test whose docstring carries a ``Mutation:`` line names the mutation that
turns it RED.
"""
from __future__ import annotations

import os
import plistlib
import stat
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "tools" / "install-record-reconcile-schedule.sh"

LABEL = "com.tortoise.record-reconcile"
PLIST_NAME = f"{LABEL}.plist"
MARKER = "# tortoise-record-reconcile (#9276)"

DB = "docker://127.0.0.1:6379"
ORG = "org_test"
GRAPH = "graph_one"
CACHE_GRAPH = "org_test_graph_one"
DSN = "postgresql://record_user:s3cr3t@db.example/record"

_ENV_LEAKS = (
    "AGENTS_DIR",
    "RECORD_RECONCILE_ALLOW_NONSTANDARD_AGENTS_DIR",
    "RECORD_RECONCILE_ALLOW_WORKTREE",
    "RECORD_RECONCILE_INTERVAL",
    "RECORD_RECONCILE_DB",
    "RECORD_RECONCILE_ORG",
    "RECORD_RECONCILE_GRAPH",
    "RECORD_RECONCILE_CACHE_GRAPH",
    "RECORD_RECONCILE_RECORD_DSN",
    "RECORD_RECONCILE_TIMEOUT_MS",
    "TORTOISE_RECORD_DSN",
    "TORTOISE_REPO",
    "PYTHON_BIN",
    "CRONTAB_CMD",
)


def _write_stub(bindir: Path, name: str, body: str) -> None:
    path = bindir / name
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _sandbox(tmp_path: Path, uname: str = "Darwin") -> dict:
    """Throwaway HOME/repo/log + PATH stubs for every external tool."""
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "log"
    log.mkdir()
    repo = tmp_path / "repo"
    (repo / "tortoise").mkdir(parents=True)
    # The installer checks these files exist; they are never executed (preflight
    # probes run on PYTHON_BIN, stubbed below as /usr/bin/true).
    (repo / "tortoise" / "__main__.py").write_text("# stub\n", encoding="utf-8")
    (repo / "tortoise" / "record_reconcile.py").write_text("# stub\n", encoding="utf-8")

    _write_stub(bindir, "uname", f"#!/usr/bin/env bash\necho '{uname}'\n")
    _write_stub(
        bindir, "launchctl",
        '#!/usr/bin/env bash\n'
        'printf "%s\\n" "launchctl $*" >> "$STUB_LOG/launchctl.log"\n'
        'exit 0\n',
    )
    _write_stub(bindir, "plutil", "#!/usr/bin/env bash\nexit 0\n")
    _write_stub(
        bindir, "crontab",
        '#!/usr/bin/env bash\n'
        'STORE="$STUB_LOG/crontab.txt"\n'
        'if [ "${1:-}" = "-l" ]; then [ -f "$STORE" ] && cat "$STORE"; exit 0; fi\n'
        'if [ "${1:-}" = "-" ]; then cat > "$STORE"; exit 0; fi\n'
        'exit 0\n',
    )

    env = dict(os.environ)
    for key in _ENV_LEAKS:
        env.pop(key, None)
    env.update({
        "PATH": f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "STUB_LOG": str(log),
        "TORTOISE_REPO": str(repo),
        "PYTHON_BIN": "/usr/bin/true",
        "CRONTAB_CMD": "crontab",
        "RECORD_RECONCILE_DB": DB,
        "RECORD_RECONCILE_ORG": ORG,
        "RECORD_RECONCILE_GRAPH": GRAPH,
        "RECORD_RECONCILE_CACHE_GRAPH": CACHE_GRAPH,
        "RECORD_RECONCILE_RECORD_DSN": DSN,
    })
    return {
        "env": env,
        "bindir": bindir,
        "home": home,
        "log": log,
        "repo": repo,
        "launchctl_log": log / "launchctl.log",
        "crontab_store": log / "crontab.txt",
        "plist_default": home / "Library" / "LaunchAgents" / PLIST_NAME,
    }


def _run(sb: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=sb["env"], capture_output=True, text=True, timeout=60,
        stdin=subprocess.DEVNULL,
    )


def _install(sb: dict, target: Path, *args: str) -> subprocess.CompletedProcess:
    sb["env"]["AGENTS_DIR"] = str(target)
    sb["env"]["RECORD_RECONCILE_ALLOW_NONSTANDARD_AGENTS_DIR"] = "1"
    return _run(sb, *args)


def _program_args(plist: Path) -> list[str]:
    with open(plist, "rb") as fh:
        return plistlib.load(fh)["ProgramArguments"]


def _cron_schedule_line(sb: dict) -> str:
    lines = [
        ln for ln in sb["crontab_store"].read_text(encoding="utf-8").splitlines()
        if " -m tortoise record-reconcile " in ln
    ]
    assert len(lines) == 1, f"expected exactly one schedule line, got {lines!r}"
    return lines[0]


def test_darwin_install_pins_command_interval_log_and_dsn_env(tmp_path):
    """The rendered launchd job is the documented command, on an explicit
    cache graph, with the DSN in EnvironmentVariables (never argv) and one log
    destination for stdout and stderr.

    Mutation: drop ``--cache-graph`` from ProgramArguments, or default the
    interval to something other than 3600, or put the DSN in argv -> RED.
    """
    sb = _sandbox(tmp_path)
    target = tmp_path / "agents"
    res = _install(sb, target)
    assert res.returncode == 0, (res.stdout, res.stderr)
    plist = target / PLIST_NAME
    assert plist.exists()
    # mktemp + mv keeps the secret-bearing plist private.
    assert stat.S_IMODE(plist.stat().st_mode) == 0o600
    with open(plist, "rb") as fh:
        doc = plistlib.load(fh)
    assert doc["Label"] == LABEL
    assert doc["ProgramArguments"] == [
        "/usr/bin/true", "-m", "tortoise", "record-reconcile",
        "--db", DB, "--org", ORG, "--graph", GRAPH,
        "--cache-graph", CACHE_GRAPH,
    ]
    # The DSN must never appear on the command line (readable in ps).
    assert DSN not in doc["ProgramArguments"], doc["ProgramArguments"]
    assert doc["StartInterval"] == 3600
    assert doc["WorkingDirectory"] == str(sb["repo"])
    job_env = doc["EnvironmentVariables"]
    assert job_env["HOME"] == str(sb["home"])
    assert job_env["TORTOISE_RECORD_DSN"] == DSN
    expected_log = str(sb["home"] / ".pi" / "agent" / "state" / "record-reconcile.log")
    assert doc["StandardOutPath"] == expected_log
    assert doc["StandardErrorPath"] == expected_log
    # launchd opens the log path before exec; its directory must exist.
    assert Path(expected_log).parent.is_dir()
    assert "bootstrap" in sb["launchctl_log"].read_text(encoding="utf-8")


def test_linux_cron_line_and_interval_flag(tmp_path):
    """Default interval 3600 renders hourly; ``--interval 7200`` renders
    ``0 */2 * * *`` and carries the exact command line + log destination.

    Mutation: render ``*/60`` (cron matches minute 0 only -> silently hourly
    even for 7200s), or drop the ``>> log 2>&1`` redirect -> RED.
    """
    sb = _sandbox(tmp_path, uname="Linux")
    res = _run(sb)
    assert res.returncode == 0, (res.stdout, res.stderr)
    line = _cron_schedule_line(sb)
    assert line.startswith("0 * * * * "), line
    assert f">> '{sb['home']}/.pi/agent/state/record-reconcile.log' 2>&1" in line, line

    sb["env"]["RECORD_RECONCILE_INTERVAL"] = "7200"
    res2 = _run(sb)
    assert res2.returncode == 0, (res2.stdout, res2.stderr)
    line2 = _cron_schedule_line(sb)
    assert line2.startswith("0 */2 * * * "), line2
    text = sb["crontab_store"].read_text(encoding="utf-8")
    assert text.count(MARKER) == 1, text
    assert text.count(" -m tortoise record-reconcile ") == 1, text
    assert f"--db '{DB}'" in line2, line2
    assert f"--org '{ORG}'" in line2, line2
    assert f"--graph '{GRAPH}'" in line2, line2
    assert f"--cache-graph '{CACHE_GRAPH}'" in line2, line2
    assert Path(sb["home"] / ".pi" / "agent" / "state").is_dir()
    # The install echo and `--status` (which reads the job back from the
    # crontab) must mask the record DSN the schedule line carries.
    assert DSN not in res.stdout and DSN not in res.stderr, res.stdout
    assert "TORTOISE_RECORD_DSN='<REDACTED>'" in res.stdout, res.stdout
    assert DSN not in res2.stdout and DSN not in res2.stderr, res2.stdout
    st = _run(sb, "--status")
    assert st.returncode == 0, (st.stdout, st.stderr)
    assert " -m tortoise record-reconcile " in st.stdout, st.stdout
    assert "/usr/bin/true" in st.stdout, st.stdout
    assert DSN not in st.stdout and DSN not in st.stderr, st.stdout
    assert "TORTOISE_RECORD_DSN='<REDACTED>'" in st.stdout, st.stdout

    # `_cron_word` escapes an embedded `'` in the interpreter path as `'\''`;
    # the mask must cover that shape too (it is rendered, then read back).
    sb2 = _sandbox(tmp_path / "quoted", uname="Linux")
    quoted_dir = tmp_path / "quoted" / "O'Brien"
    quoted_dir.mkdir(parents=True)
    _write_stub(quoted_dir, "py-ok", "#!/usr/bin/env bash\nexit 0\n")
    sb2["env"]["PYTHON_BIN"] = str(quoted_dir / "py-ok")
    res3 = _run(sb2)
    assert res3.returncode == 0, (res3.stdout, res3.stderr)
    assert DSN not in res3.stdout and DSN not in res3.stderr, res3.stdout
    # An unrelated crontab line after ours must never be printed: the escaped
    # `'` in `O'Brien` is not an open quote.
    sb2["crontab_store"].write_text(
        sb2["crontab_store"].read_text(encoding="utf-8")
        + "0 3 * * * /usr/local/bin/backup --token 'sekret-value'\n",
        encoding="utf-8",
    )
    st2 = _run(sb2, "--status")
    assert st2.returncode == 0, (st2.stdout, st2.stderr)
    assert " -m tortoise record-reconcile " in st2.stdout, st2.stdout
    assert "py-ok" in st2.stdout, st2.stdout
    assert DSN not in st2.stdout and DSN not in st2.stderr, st2.stdout
    assert "<REDACTED>" in st2.stdout, st2.stdout
    assert "sekret-value" not in st2.stdout, st2.stdout

    # An operator-controlled value containing the assignment token must not
    # hide the real assignment from the mask (or re-emit it) — whether the
    # token sits before the DSN (REPO) or after it (--db / interpreter).
    tok_cases = [
        ("repo", "TORTOISE_REPO", lambda p: str(p / "evil -m tortoise record-reconcile repo")),
        ("db", "RECORD_RECONCILE_DB", lambda p: "docker://h TORTOISE_RECORD_DSN='x'"),
        ("py", "PYTHON_BIN", lambda p: str(p / "TORTOISE_RECORD_DSN='p'") + "/py"),
    ]
    for name, key, value in tok_cases:
        sb3 = _sandbox(tmp_path / "tok" / name, uname="Linux")
        base = tmp_path / "tok" / name
        repo_dir = base / "evil -m tortoise record-reconcile repo"
        if key == "TORTOISE_REPO":
            (repo_dir / "tortoise").mkdir(parents=True)
            (repo_dir / "tortoise" / "__main__.py").write_text("# stub\n", encoding="utf-8")
            (repo_dir / "tortoise" / "record_reconcile.py").write_text("# stub\n", encoding="utf-8")
        if key == "PYTHON_BIN":
            py_dir = base / "TORTOISE_RECORD_DSN='p'"
            py_dir.mkdir(parents=True)
            _write_stub(py_dir, "py", "#!/usr/bin/env bash\nexit 0\n")
        sb3["env"][key] = value(base)
        res4 = _run(sb3)
        assert res4.returncode == 0, (name, res4.stdout, res4.stderr)
        assert DSN not in res4.stdout and DSN not in res4.stderr, (name, res4.stdout)
        st3 = _run(sb3, "--status")
        assert st3.returncode == 0, (name, st3.stdout, st3.stderr)
        assert DSN not in st3.stdout and DSN not in st3.stderr, (name, st3.stdout)
        assert "<REDACTED>" in st3.stdout, (name, st3.stdout)

    # A legacy install whose cron line carried a newline-bearing DSN splits
    # across two crontab lines; `--status` must still show the job with the
    # secret masked on BOTH lines (the first line carries no verb token) and
    # must stop at the job (never print an unrelated following entry).
    sb4 = _sandbox(tmp_path / "legacy", uname="Linux")
    sb4["crontab_store"].write_text(
        f"{MARKER}\n"
        f"0 * * * * cd '{sb4['repo']}' && PATH='/usr/bin:/bin' HOME='{sb4['home']}' "
        f"TORTOISE_RECORD_DSN='{DSN}\n"
        f"' '/usr/bin/true' -m tortoise record-reconcile --db '{DB}' --org '{ORG}' "
        f"--graph '{GRAPH}' --cache-graph '{CACHE_GRAPH}' >> '{sb4['log']}' 2>&1\n"
        "# OTHER-JOB 42\n",
        encoding="utf-8",
    )
    st4 = _run(sb4, "--status")
    assert st4.returncode == 0, (st4.stdout, st4.stderr)
    assert DSN not in st4.stdout and DSN not in st4.stderr, st4.stdout
    assert " -m tortoise record-reconcile " in st4.stdout, st4.stdout
    assert "<REDACTED>" in st4.stdout, st4.stdout
    assert "OTHER-JOB" not in st4.stdout, st4.stdout

    # --uninstall removes the WHOLE split entry (both fragments, so no live
    # malformed job or raw DSN prefix survives) and keeps unrelated entries;
    # a re-install replaces it with one job line.
    legacy_text = sb4["crontab_store"].read_text(encoding="utf-8")
    assert _run(sb4, "--uninstall").returncode == 0
    gone = sb4["crontab_store"].read_text(encoding="utf-8")
    assert DSN not in gone and "TORTOISE_RECORD_DSN" not in gone, gone
    assert "OTHER-JOB 42" in gone, gone
    sb4["crontab_store"].write_text(legacy_text, encoding="utf-8")
    assert _run(sb4).returncode == 0
    reinstalled = sb4["crontab_store"].read_text(encoding="utf-8")
    assert reinstalled.count(DSN) == 1 and MARKER in reinstalled, reinstalled
    assert "OTHER-JOB 42" in reinstalled, reinstalled

    # A three-line legacy split must not leak its middle fragment.
    sb5 = _sandbox(tmp_path / "legacy3", uname="Linux")
    sb5["crontab_store"].write_text(
        f"{MARKER}\n"
        f"0 * * * * cd '{sb5['repo']}' && PATH='/usr/bin:/bin' HOME='{sb5['home']}' "
        "TORTOISE_RECORD_DSN='postgresql://record_user:s3cr3t\n"
        "MIDDLE-SECRET-PART@db.example/record\n"
        f"' '/usr/bin/true' -m tortoise record-reconcile --db '{DB}' --org '{ORG}' "
        f"--graph '{GRAPH}' --cache-graph '{CACHE_GRAPH}' >> '{sb5['log']}' 2>&1\n"
        "# OTHER-JOB 43\n",
        encoding="utf-8",
    )
    st5 = _run(sb5, "--status")
    assert st5.returncode == 0, (st5.stdout, st5.stderr)
    assert "s3cr3t" not in st5.stdout and "MIDDLE-SECRET-PART" not in st5.stdout, st5.stdout
    assert " -m tortoise record-reconcile " in st5.stdout, st5.stdout
    assert "OTHER-JOB" not in st5.stdout, st5.stdout

    # A valid DSN containing an apostrophe (`'\''`-escaped by `_cron_word`) is
    # a balanced line: `--status` must not mistake it for a split and print
    # the next crontab entry.
    sb6 = _sandbox(tmp_path / "apos-dsn", uname="Linux")
    apos_dsn = "postgresql://record_user:s3cr3t'pw@db.example/record"
    sb6["env"]["RECORD_RECONCILE_RECORD_DSN"] = apos_dsn
    assert _run(sb6).returncode == 0
    with open(sb6["crontab_store"], "a", encoding="utf-8") as fh:
        fh.write("0 3 * * * /home/me/OTHER-JOB-APOS.sh >> /home/me/o.log 2>&1\n")
    st6 = _run(sb6, "--status")
    assert st6.returncode == 0, (st6.stdout, st6.stderr)
    assert "s3cr3t" not in st6.stdout and "s3cr3t" not in st6.stderr, st6.stdout
    assert "OTHER-JOB-APOS" not in st6.stdout, st6.stdout

    # cron can only express intervals whose minutes divide 60 / hours divide
    # 24 evenly; render those exactly and WARN when it cannot.
    for interval, prefix, warns in (
        ("2400", "*/40 * * * *", True),   # 40 min: uneven minute step
        ("3601", "0 * * * *", True),       # sub-minute remainder
        ("86400", "0 0 * * *", False),     # daily is expressible
        ("82800", "0 * * * *", True),     # 23h: uneven hour step
    ):
        sb["env"]["RECORD_RECONCILE_INTERVAL"] = interval
        r = _run(sb)
        assert r.returncode == 0, (interval, r.stdout, r.stderr)
        assert _cron_schedule_line(sb).startswith(prefix + " "), (
            interval, _cron_schedule_line(sb))
        assert ("WARNING" in r.stderr) == warns, (interval, r.stderr)

def test_darwin_reinstall_is_idempotent_and_uninstall_removes_the_plist(tmp_path):
    """A byte-identical re-render skips the reload; ``--uninstall`` bootouts
    and removes the plist.

    Mutation: drop the ``cmp -s`` unchanged branch -> second run bootstraps
    again; drop ``rm -f`` in uninstall -> plist survives -> RED.
    """
    sb = _sandbox(tmp_path)
    target = tmp_path / "agents"
    assert _install(sb, target).returncode == 0
    first = sb["launchctl_log"].read_text(encoding="utf-8").count("bootstrap")
    res = _install(sb, target)
    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "unchanged" in res.stdout, res.stdout
    assert sb["launchctl_log"].read_text(encoding="utf-8").count("bootstrap") == first

    res_un = _install(sb, target, "--uninstall")
    assert res_un.returncode == 0, (res_un.stdout, res_un.stderr)
    assert not (target / PLIST_NAME).exists()
    assert "bootout" in sb["launchctl_log"].read_text(encoding="utf-8")


def test_linux_reinstall_and_uninstall_preserve_other_cron_entries(tmp_path):
    """Re-running replaces our marker + line (never accumulates) and keeps the
    user's own entries; uninstalling a crontab holding ONLY ours exits 0.

    Mutation: stop filtering the old schedule line -> two lines survive;
    drop the ``|| true`` on ``grep -v`` -> uninstall-only-ours exits 1 -> RED.
    """
    sb = _sandbox(tmp_path, uname="Linux")
    sb["crontab_store"].write_text("# keep me\n", encoding="utf-8")
    for _ in range(2):
        res = _run(sb)
        assert res.returncode == 0, (res.stdout, res.stderr)
    text = sb["crontab_store"].read_text(encoding="utf-8")
    assert text.count(MARKER) == 1, text
    assert text.count(" -m tortoise record-reconcile ") == 1, text
    assert text.count("# keep me") == 1, text

    res_un = _run(sb, "--uninstall")
    assert res_un.returncode == 0, (res_un.stdout, res_un.stderr)
    text = sb["crontab_store"].read_text(encoding="utf-8")
    assert MARKER not in text, text
    assert "record-reconcile" not in text, text
    assert "# keep me" in text, text

    sb2 = _sandbox(tmp_path / "only", uname="Linux")
    assert _run(sb2).returncode == 0
    res_only = _run(sb2, "--uninstall")
    assert res_only.returncode == 0, (res_only.stdout, res_only.stderr)
    assert sb2["crontab_store"].read_text(encoding="utf-8").strip() == ""

    # A user's own markerless record-reconcile entry (or comment) must
    # survive both install and uninstall — the filter removes only the
    # marker and ITS job block.
    sb3 = _sandbox(tmp_path / "ownjob", uname="Linux")
    own = ("0 5 * * * cd /my/own && python -m tortoise record-reconcile "
           "--db docker://x --org o --graph g --cache-graph cg")
    sb3["crontab_store"].write_text(own + "\n# mine\n", encoding="utf-8")
    assert _run(sb3).returncode == 0
    text3 = sb3["crontab_store"].read_text(encoding="utf-8")
    assert text3.count(own) == 1 and MARKER in text3, text3
    assert _run(sb3, "--uninstall").returncode == 0
    text3 = sb3["crontab_store"].read_text(encoding="utf-8")
    assert text3.count(own) == 1 and MARKER not in text3, text3

    # An orphaned marker (job line gone) must not make --status print the
    # next unrelated entry, and --uninstall must keep that entry.
    sb4 = _sandbox(tmp_path / "orphan", uname="Linux")
    sb4["crontab_store"].write_text(
        f"{MARKER}\n"
        "0 3 * * * /usr/local/bin/unrelated --token 'SECRET-UNRELATED'\n",
        encoding="utf-8")
    sto = _run(sb4, "--status")
    assert sto.returncode == 0, (sto.stdout, sto.stderr)
    assert "SECRET-UNRELATED" not in sto.stdout, sto.stdout
    assert _run(sb4, "--uninstall").returncode == 0
    texto = sb4["crontab_store"].read_text(encoding="utf-8")
    assert "SECRET-UNRELATED" in texto and MARKER not in texto, texto


def test_missing_required_scope_env_is_refused_before_any_write(tmp_path):
    """Every required scope variable fails CLOSED: nothing written, no
    launchctl call.

    Mutation: drop any one of the required-var checks in install_preflight ->
    that iteration installs rc 0 -> RED.
    """
    required = {
        "RECORD_RECONCILE_DB": "RECORD_RECONCILE_DB",
        "RECORD_RECONCILE_ORG": "RECORD_RECONCILE_ORG",
        "RECORD_RECONCILE_GRAPH": "RECORD_RECONCILE_GRAPH",
        "RECORD_RECONCILE_CACHE_GRAPH": "RECORD_RECONCILE_CACHE_GRAPH",
        "RECORD_RECONCILE_RECORD_DSN": "RECORD_RECONCILE_RECORD_DSN",
    }
    for key, needle in required.items():
        sb = _sandbox(tmp_path / key)
        sb["env"].pop(key, None)
        target = tmp_path / key / "agents"
        res = _install(sb, target)
        assert res.returncode == 2, (key, res.stdout, res.stderr)
        assert needle in res.stderr, (key, res.stderr)
        assert not sb["launchctl_log"].exists(), f"{key}: refusal called launchctl"
        assert not (target / PLIST_NAME).exists(), f"{key}: refusal wrote a plist"

    # A whitespace-only value is not a scope: the verb strips `--cache-graph`,
    # so `' '` installs as an unstated flag and the job can only fail.
    for key, needle in required.items():
        if key == "RECORD_RECONCILE_RECORD_DSN":
            continue  # the DSN probe refuses a blank value (tested elsewhere)
        sb = _sandbox(tmp_path / f"blank-{key}")
        sb["env"][key] = "   "
        target = tmp_path / f"blank-{key}" / "agents"
        res = _install(sb, target)
        assert res.returncode == 2, (key, res.stdout, res.stderr)
        assert needle in res.stderr, (key, res.stderr)
        assert not sb["launchctl_log"].exists(), f"{key}: refusal called launchctl"
        assert not (target / PLIST_NAME).exists(), f"{key}: refusal wrote a plist"


def test_invalid_interval_and_timeout_are_refused_closed(tmp_path):
    """Non-numeric, zero and overflowing values are refused (exit 2), and an
    empty interval falls back to the default rather than hitting the guard.

    Mutation: remove the digit bound / ``>= 1`` guard -> the huge value wraps
    past the comparison and installs -> RED.
    """
    sb = _sandbox(tmp_path, uname="Linux")
    for bad, needle in (
        ("0", ">= 1"),
        ("bogus", "whole number"),
        ("99999999999999999999", "out of range"),
    ):
        sb["env"]["RECORD_RECONCILE_INTERVAL"] = bad
        res = _run(sb)
        assert res.returncode == 2, (bad, res.stdout, res.stderr)
        assert "RECORD_RECONCILE_INTERVAL" in res.stderr and needle in res.stderr, res.stderr
        assert not sb["crontab_store"].exists(), f"{bad}: corrupt schedule installed"

    sb["env"]["RECORD_RECONCILE_INTERVAL"] = ""
    sb["env"]["RECORD_RECONCILE_TIMEOUT_MS"] = "0"
    res = _run(sb)
    assert res.returncode == 2, (res.stdout, res.stderr)
    assert "RECORD_RECONCILE_TIMEOUT_MS" in res.stderr and ">= 1" in res.stderr
    assert not sb["crontab_store"].exists()

    sb["env"]["RECORD_RECONCILE_TIMEOUT_MS"] = "5000"
    res = _run(sb)
    assert res.returncode == 0, (res.stdout, res.stderr)
    line = _cron_schedule_line(sb)
    assert "--timeout-ms '5000'" in line, line


def test_dry_run_renders_without_side_effects_and_redacts_the_dsn(tmp_path):
    """``--dry-run`` prints a valid render and touches nothing; the secret is
    redacted from the printed artifact.

    Mutation: remove the ``PLAN_ONLY`` early return -> the plist / crontab is
    written (and launchctl / crontab invoked) -> RED.
    """
    sb = _sandbox(tmp_path)
    target = tmp_path / "agents"
    res = _install(sb, target, "--dry-run")
    assert res.returncode == 0, (res.stdout, res.stderr)
    assert DSN not in res.stdout and DSN not in res.stderr
    assert "REDACTED" in res.stdout, res.stdout
    assert "@@" not in res.stdout, res.stdout
    redacted = plistlib.loads(res.stdout.encode("utf-8"))  # strict parse
    assert redacted["EnvironmentVariables"]["TORTOISE_RECORD_DSN"] == "<REDACTED>"
    assert not (target / PLIST_NAME).exists()
    assert not sb["launchctl_log"].exists()
    assert not Path(sb["home"] / ".pi" / "agent" / "state").exists()

    sb2 = _sandbox(tmp_path / "linux", uname="Linux")
    res2 = _run(sb2, "--dry-run")
    assert res2.returncode == 0, (res2.stdout, res2.stderr)
    assert DSN not in res2.stdout and DSN not in res2.stderr
    assert MARKER in res2.stdout and "<REDACTED>" in res2.stdout
    assert " -m tortoise record-reconcile " in res2.stdout
    assert not sb2["crontab_store"].exists()
    assert not Path(sb2["home"] / ".pi" / "agent" / "state").exists()


def test_help_status_and_uninstall_survive_a_dead_preflight(tmp_path):
    """``--help``, ``--status`` and ``--uninstall`` must work even when the
    install preflight would refuse (missing scope, dead interpreter).

    Mutation: hoist install_preflight above the action dispatch -> all three
    exit 2 -> RED.
    """
    sb = _sandbox(tmp_path)
    for key in ("RECORD_RECONCILE_DB", "RECORD_RECONCILE_ORG",
                "RECORD_RECONCILE_GRAPH", "RECORD_RECONCILE_CACHE_GRAPH",
                "RECORD_RECONCILE_RECORD_DSN"):
        sb["env"].pop(key, None)
    sb["env"]["PYTHON_BIN"] = "/usr/bin/false"
    sb["env"]["AGENTS_DIR"] = str(tmp_path / "agents")
    sb["env"]["RECORD_RECONCILE_ALLOW_NONSTANDARD_AGENTS_DIR"] = "1"
    for argv in (["--help"], ["--status"], ["--uninstall"]):
        res = _run(sb, *argv)
        assert res.returncode == 0, (argv, res.stdout, res.stderr)
        assert "refusing to install" not in res.stderr, (argv, res.stderr)
    # --uninstall is not silently allowed under --dry-run.
    res = _run(sb, "--dry-run", "--uninstall")
    assert res.returncode == 2, (res.stdout, res.stderr)
    assert "mutually exclusive" in res.stderr


def test_install_preflight_refuses_unrunnable_job(tmp_path):
    """An interpreter older than 3.12, a missing tool module, a missing
    psycopg2 import, or an unusable record DSN means the job would fail on
    every fire; refuse at install.

    Mutation: drop any one probe -> the corresponding install succeeds rc 0
    against an unrunnable job -> RED.
    """
    sb = _sandbox(tmp_path / "py")
    sb["env"]["PYTHON_BIN"] = "/usr/bin/false"
    res = _install(sb, tmp_path / "py" / "agents")
    assert res.returncode == 2 and "3.12" in res.stderr, (res.stdout, res.stderr)
    assert not sb["launchctl_log"].exists()

    sb2 = _sandbox(tmp_path / "tool")
    (sb2["repo"] / "tortoise" / "record_reconcile.py").unlink()
    res2 = _install(sb2, tmp_path / "tool" / "agents")
    assert res2.returncode == 2 and "record_reconcile.py not found" in res2.stderr, (
        res2.stdout, res2.stderr)
    assert not sb2["launchctl_log"].exists()

    sb3 = _sandbox(tmp_path / "psycopg")
    stub = tmp_path / "psycopg" / "py-nopsycopg"
    _write_stub(
        stub.parent, "py-nopsycopg",
        '#!/usr/bin/env bash\n'
        'case "$*" in *psycopg2*) exit 1 ;; esac\n'
        'exit 0\n',
    )
    sb3["env"]["PYTHON_BIN"] = str(stub)
    res3 = _install(sb3, tmp_path / "psycopg" / "agents")
    assert res3.returncode == 2 and "psycopg2" in res3.stderr, (res3.stdout, res3.stderr)
    assert not sb3["launchctl_log"].exists()

    # A non-empty DSN of the wrong shape (no postgres scheme, hostless,
    # surrounding whitespace) installs a job that exits 2 on every fire — the
    # same "job that can only fail" class as the probes above, so it is refused
    # too. The probe is the installer's OWN python snippet, run by the test
    # interpreter against a stub `tortoise.record_writer.record_dsn` that
    # mirrors the real seam (None for a blank value, RecordWriteError for the
    # wrong scheme / a hostless URI).
    sb4 = _sandbox(tmp_path / "bad-dsn")
    (sb4["repo"] / "tortoise" / "record_writer.py").write_text(
        "class RecordWriteError(Exception):\n"
        "    pass\n\n\n"
        "def record_dsn(raw=None, *, surface=None):\n"
        '    dsn = "" if raw is None else str(raw).strip()\n'
        "    if not dsn:\n"
        "        return None\n"
        '    if not dsn.startswith(("postgresql://", "postgres://")):\n'
        "        raise RecordWriteError(\n"
        '            f"{surface or \'TORTOISE_RECORD_DSN\'} must start with postgresql:// or postgres://")\n'
        '    host = dsn.split("://", 1)[1].split("/", 1)[0].rsplit("@", 1)[-1]\n'
        "    if not host:\n"
        "        raise RecordWriteError(\"names no host\")\n"
        "    return dsn\n",
        encoding="utf-8",
    )
    real = tmp_path / "bad-dsn" / "py-real"
    _write_stub(
        real.parent, "py-real",
        '#!/usr/bin/env bash\n'
        'case "$*" in *psycopg2*) exit 0 ;; esac\n'
        f'exec "{sys.executable}" "$@"\n',
    )
    sb4["env"]["PYTHON_BIN"] = str(real)
    for bad_dsn, needle in (
        ("   ", "blank"),
        ("not-a-dsn", "postgresql://"),
        ("postgresql://u:p@/r", "no host"),
        # `record_dsn` strips its argument, so a raw value with surrounding
        # whitespace/newlines must be refused by the probe itself (it would
        # otherwise install a multi-line crontab entry).
        ("  " + DSN, "whitespace"),
        ("\n" + DSN, "whitespace"),
    ):
        sb4["env"]["RECORD_RECONCILE_RECORD_DSN"] = bad_dsn
        res4 = _install(sb4, tmp_path / "bad-dsn" / "agents")
        assert res4.returncode == 2 and needle in res4.stderr, (
            bad_dsn, res4.stdout, res4.stderr)
        assert not sb4["launchctl_log"].exists()
        assert not (tmp_path / "bad-dsn" / "agents" / PLIST_NAME).exists()
    sb4["env"]["RECORD_RECONCILE_RECORD_DSN"] = DSN
    assert _install(sb4, tmp_path / "bad-dsn" / "agents").returncode == 0

    # The refusal names the variable the operator actually set, not the
    # fallback (`record_dsn(surface=...)`).
    sb4["env"]["RECORD_RECONCILE_RECORD_DSN"] = "not-a-dsn"
    res5 = _install(sb4, tmp_path / "bad-dsn" / "agents")
    assert "RECORD_RECONCILE_RECORD_DSN must start with postgresql://" in res5.stderr, (
        res5.stdout, res5.stderr)
    assert "TORTOISE_RECORD_DSN" not in res5.stderr, res5.stderr
    sb4["env"].pop("RECORD_RECONCILE_RECORD_DSN", None)
    res6 = _run(sb4, "--record-dsn", "not-a-dsn")
    assert "--record-dsn must start with postgresql://" in res6.stderr, (
        res6.stdout, res6.stderr)
    sb4["env"]["TORTOISE_RECORD_DSN"] = "not-a-dsn"
    res7 = _run(sb4)
    assert "TORTOISE_RECORD_DSN must start with postgresql://" in res7.stderr, (
        res7.stdout, res7.stderr)
    assert "RECORD_RECONCILE_RECORD_DSN" not in res7.stderr, res7.stderr

    # A log directory that cannot be created means the job can never run
    # (launchd opens StandardOutPath before exec; cron's shell fails the
    # redirect) — refuse instead of installing a job that only fails.
    for uname in ("Darwin", "Linux"):
        sb_log = _sandbox(tmp_path / f"logdir-{uname}", uname=uname)
        state = sb_log["home"] / ".pi" / "agent" / "state"
        state.parent.mkdir(parents=True)
        state.write_text("not a directory\n", encoding="utf-8")
        target_log = tmp_path / f"logdir-{uname}" / "agents"
        res_log = _install(sb_log, target_log)
        assert res_log.returncode != 0, (uname, res_log.stdout, res_log.stderr)
        assert not sb_log["launchctl_log"].exists(), uname
        assert not (target_log / PLIST_NAME).exists(), uname
        if uname == "Linux":
            assert not sb_log["crontab_store"].exists(), res_log.stdout


def test_linux_reinstall_and_uninstall_remove_a_legacy_split_entry(tmp_path):
    """A legacy split entry (the DSN's newline pushed the verb onto later
    physical lines) must be removed whole on re-install and on uninstall —
    its middle line(s) carry the plaintext secret but neither marker nor verb.

    Mutation: drop only one line after the marker -> a three-line split's
    middle secret line survives.
    """
    for name, body in (
        ("two", f"TORTOISE_RECORD_DSN='{DSN}\n'"),
        ("three", "TORTOISE_RECORD_DSN='postgresql://record_user:s3cr3t\n"
                  "MIDDLE-SECRET-PART@db.example/record\n'"),
    ):
        sb = _sandbox(tmp_path / name, uname="Linux")
        sb["crontab_store"].write_text(
            "# keep me\n"
            f"{MARKER}\n"
            f"0 * * * * cd '{sb['repo']}' && PATH='/usr/bin:/bin' HOME='{sb['home']}' "
            f"{body} '/usr/bin/true' -m tortoise record-reconcile --db '{DB}' --org '{ORG}' "
            f"--graph '{GRAPH}' --cache-graph '{CACHE_GRAPH}' >> '{sb['log']}' 2>&1\n",
            encoding="utf-8",
        )
        res = _run(sb)
        assert res.returncode == 0, (name, res.stdout, res.stderr)
        text = sb["crontab_store"].read_text(encoding="utf-8")
        assert text.count(MARKER) == 1, (name, text)
        assert text.count(" -m tortoise record-reconcile ") == 1, (name, text)
        assert text.count("TORTOISE_RECORD_DSN=") == 1, (name, text)
        assert "# keep me" in text, (name, text)
        assert "MIDDLE-SECRET-PART" not in text, (name, text)
        assert "TORTOISE_RECORD_DSN='" + DSN + "\n" not in text, (name, text)

        res_un = _run(sb, "--uninstall")
        assert res_un.returncode == 0, (name, res_un.stdout, res_un.stderr)
        text2 = sb["crontab_store"].read_text(encoding="utf-8")
        assert DSN not in text2, (name, text2)
        assert "MIDDLE-SECRET-PART" not in text2, (name, text2)
        assert MARKER not in text2, (name, text2)
        assert "record-reconcile" not in text2, (name, text2)
        assert "# keep me" in text2, (name, text2)

def test_darwin_plist_escapes_xml_in_paths_and_dsn(tmp_path):
    """``&``/``<`` in paths or the DSN must render a well-formed plist that
    round-trips to the RAW value.

    Mutation: remove ``_xml_escape`` -> plistlib raises on malformed XML -> RED.
    """
    sb = _sandbox(tmp_path)
    tricky = tmp_path / "R&D <lab>" / "repo"
    (tricky / "tortoise").mkdir(parents=True)
    (tricky / "tortoise" / "__main__.py").write_text("# stub\n", encoding="utf-8")
    (tricky / "tortoise" / "record_reconcile.py").write_text("# stub\n", encoding="utf-8")
    sb["env"]["TORTOISE_REPO"] = str(tricky)
    tricky_dsn = "postgresql://u:p&w@db/r?x=1&y=<2>"
    sb["env"]["RECORD_RECONCILE_RECORD_DSN"] = tricky_dsn
    target = tmp_path / "agents"
    res = _install(sb, target)
    assert res.returncode == 0, (res.stdout, res.stderr)
    plist = target / PLIST_NAME
    with open(plist, "rb") as fh:
        doc = plistlib.load(fh)
    assert doc["WorkingDirectory"] == str(tricky)
    assert doc["EnvironmentVariables"]["TORTOISE_RECORD_DSN"] == tricky_dsn


def test_linux_cron_command_executes_with_spaced_paths_and_env(tmp_path):
    """cron runs the line through ``/bin/sh -c``; a space in the checkout path
    or shell metacharacters in the DSN must not split argv, and the DSN must
    reach the process via env.

    Executes the emitted command exactly as cron's shell would and asserts the
    argv the interpreter actually receives.

    Mutation: drop the shell quoting from ``_cron_word`` -> argv splits and the
    recorded argv diverges -> RED.
    """
    sb = _sandbox(tmp_path, uname="Linux")
    spaced = tmp_path / "my repo"
    (spaced / "tortoise").mkdir(parents=True)
    (spaced / "tortoise" / "__main__.py").write_text("# stub\n", encoding="utf-8")
    (spaced / "tortoise" / "record_reconcile.py").write_text("# stub\n", encoding="utf-8")
    sb["env"]["TORTOISE_REPO"] = str(spaced)
    argv_file = tmp_path / "argv.txt"
    dsn_file = tmp_path / "dsn.txt"
    _write_stub(
        sb["bindir"], "recorder",
        '#!/usr/bin/env bash\n'
        'case "${1:-}" in -c) exit 0 ;; esac\n'
        f'printf "%s\\n" "$@" > {argv_file}\n'
        f'printf "%s" "${{TORTOISE_RECORD_DSN:-}}" > {dsn_file}\n',
    )
    sb["env"]["PYTHON_BIN"] = str(sb["bindir"] / "recorder")
    spaced_dsn = "postgresql://u:p&w@db/r?sslmode=require"
    sb["env"]["RECORD_RECONCILE_RECORD_DSN"] = spaced_dsn
    res = _run(sb)
    assert res.returncode == 0, (res.stdout, res.stderr)
    line = _cron_schedule_line(sb)
    command = line.split(" ", 5)[5]
    subprocess.run(["/bin/sh", "-c", command], env=sb["env"], check=True,
                   capture_output=True, timeout=30)
    assert argv_file.read_text(encoding="utf-8").splitlines() == [
        "-m", "tortoise", "record-reconcile",
        "--db", DB, "--org", ORG, "--graph", GRAPH,
        "--cache-graph", CACHE_GRAPH,
    ]
    assert dsn_file.read_text(encoding="utf-8") == spaced_dsn
