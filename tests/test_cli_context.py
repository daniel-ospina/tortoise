"""Tests for `tortoise context` CLI (#7840 auto-inject) — memory digest for
agent session-start hooks.

Runnable with: .venv/bin/python -m pytest tests/test_cli_context.py -v
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK


@pytest.fixture(autouse=True)
def _home_isolated(monkeypatch, tmp_path):
    """#1708 D9: never read the developer's real ~/.tortoise credentials (a
    global config would flip `tortoise context` to hosted mode), and never
    resolve a stray ./.tortoise file in the pytest CWD."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def db_env():
    """Temp database wired via TORTOISE_DB_PATH."""
    d = tempfile.mkdtemp(prefix="tortoise_ctx_test_")
    db_path = os.path.join(d, "test.db")
    old_path = os.environ.get("TORTOISE_DB_PATH")
    old_uri = os.environ.get("TORTOISE_DB_URI")
    os.environ["TORTOISE_DB_PATH"] = db_path
    os.environ.pop("TORTOISE_DB_URI", None)
    sdk = TortoiseSDK(db_path=db_path)
    yield sdk
    sdk.close()
    if old_path is None:
        os.environ.pop("TORTOISE_DB_PATH", None)
    else:
        os.environ["TORTOISE_DB_PATH"] = old_path
    if old_uri is None:
        os.environ.pop("TORTOISE_DB_URI", None)
    else:
        os.environ["TORTOISE_DB_URI"] = old_uri
    shutil.rmtree(d, ignore_errors=True)


def _run_context():
    """Invoke `tortoise context` (main returns int; only __main__ raises)."""
    from tortoise.__main__ import main
    return main(["context"])


def _delenv_falkordb(monkeypatch):
    """Isolate the legacy FALKORDB_* trio (#715 P2 conf 55): the honoring
    branch in _resolve_db_target only fires when these are explicitly set,
    so tests asserting embedded behavior must clear them explicitly."""
    for k in ("FALKORDB_HOST", "FALKORDB_PORT", "FALKORDB_PASSWORD"):
        monkeypatch.delenv(k, raising=False)


def _embedded_daemon_alive(db_path: str) -> bool:
    """True while a LIVE redis-server still serves the embedded store.

    Pins the DAEMON, not the registry: redislite's ``<db>.settings`` registry
    is removed only by the client that STARTED the daemon, so registry-
    absence is order-dependent (an attaching client shuts the daemon down but
    leaves the registry behind). A surviving registry whose pidfile names a
    live pid IS the leak; a vanished pidfile is itself proof the daemon
    exited (Redis removes its own pidfile on graceful shutdown), so its
    absence must not read as failure.

    Fail-CLOSED, because this is an assertion oracle: a registry or pidfile
    that cannot be read is "undetermined", and undetermined must read as
    alive so the pin reds loudly. Returning False there would let a live leak
    pass the assertion silently — the one direction an oracle may not fail.
    Non-object shapes count as unreadable too: a top-level JSON list/str/int
    has no `.get`, so the read stays inside the handler that maps any such
    failure to True, and a non-string `pidfile` (a corrupt registry can hold a
    list, or an oversized integer — which `os.path.exists` would RAISE on
    `OverflowError`, since an `int` is taken as a file descriptor) is True as
    well. And a non-positive pid: ``os.kill(0, 0)`` probes the caller's own
    process GROUP and ``os.kill(-1, 0)`` broadcasts, so a corrupt pid of
    ``0``/``-1`` would otherwise report a healthy daemon (the same guard
    `embedded_reaper._owner_records` carries, for the same reason).
    """
    import json

    settings = db_path + ".settings"
    if not os.path.exists(settings):
        return False
    try:
        with open(settings) as fh:
            reg = json.load(fh)
        pidfile = reg.get("pidfile")
    except Exception:
        # unreadable registry, or a non-object top level — undetermined
        return True
    if pidfile is not None and not isinstance(pidfile, str):
        return True  # corrupt field — undetermined, fail closed
    if not pidfile or not os.path.exists(pidfile):
        return False  # Redis unlinks its pidfile on graceful shutdown
    try:
        with open(pidfile) as fh:
            pid = int(fh.read().strip())
    except Exception:
        return True  # torn/unparseable pidfile — undetermined, fail closed
    if pid <= 0:
        return True  # 0/-1 would probe our own process group
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, other uid — fail closed
    return True


def _registry_field(db_path: str, field: str) -> str | None:
    """A string field of the daemon's own `.settings` registry, or None.

    Non-string values are None rather than passed through: a corrupted
    registry must not raise out of the reclaim (its sibling oracle
    `_embedded_daemon_alive` hardens the same input, and a raise would turn a
    clean red into an ERROR *and* leave the daemon unreclaimed).
    """
    import json

    try:
        with open(db_path + ".settings") as fh:
            value = json.load(fh).get(field)
    except Exception:
        return None
    return value if isinstance(value, str) and value else None


def _pid_is_this_daemon(pid: int, unixsocket: str | None) -> bool:
    """True only when `pid` really is a redis-server for THIS daemon.

    The identity check the production reaper uses (#1642 FIX 5), reused here
    because the reclaim must never signal a process it has not identified: a
    pidfile can outlive its daemon, and a recycled pid belongs to an
    unrelated process.

    Both sides of the socket-dir comparison are realpath'd:
    `_socket_dir_from_cmdline` returns a resolved path, while the registry's
    `unixsocket` is redislite's raw `mkdtemp` path — on macOS those differ by
    the `/private` prefix for every tempdir, so comparing them unresolved
    makes this gate always False and silently disables the fallback it guards.

    With no `unixsocket` on record the identity degrades to "is a
    redis-server", so it is only a weak guard there; the socket path is the
    identity that makes pid reuse impossible.
    """
    from tortoise.embedded_reaper import _cmdline, _socket_dir_from_cmdline

    if "redis-server" not in _cmdline(pid):
        return False
    if unixsocket is None:
        return True  # weak identity — see docstring
    return _socket_dir_from_cmdline(pid) == os.path.dirname(os.path.realpath(unixsocket))


def _reclaim_leaked_daemon(db_path: str) -> int | None:
    """Reclaim a leaked daemon; return None when there was none.

    Used as the SUBJECT of the pin's assertion
    (`leaked_pid = _reclaim_leaked_daemon(db_path)` then `assert leaked_pid is
    None`), so the cleanup runs before the assert can fire. That ordering is
    load-bearing rather than tidy: on the reverted build the shared-release
    branch reclaims nothing, so a red pin would otherwise bequeath the very
    orphan it reports — one per retry, on a leg whose leak threshold is 0
    (#4496 review, P2).

    Returns the reclaimed pid, or -1 for a live daemon whose pid could not be
    determined (still a red — the value is only ever a diagnostic here).

    Reclaimed through the registry's OWN `unixsocket` rather than by signal:
    `SHUTDOWN NOSAVE` on that path can only reach the server listening on it,
    so pid reuse cannot make this helper kill an unrelated process on the
    socket path. The pidfile pid is only a fallback, and only after
    `_pid_is_this_daemon` identifies it as a redis-server for this exact
    socket dir (#4496 review cycles 2 and 3).
    """
    if not _embedded_daemon_alive(db_path):
        return None
    # `pidfile` is the registry's PATH to the pidfile; the pid is its content.
    pid = None
    pidfile = _registry_field(db_path, "pidfile")
    if pidfile:
        try:
            with open(pidfile) as fh:
                pid = int(fh.read().strip())
        except Exception:
            pid = None
        if pid is not None and pid <= 0:
            pid = None
    unixsocket = _registry_field(db_path, "unixsocket")
    if unixsocket:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(2.0)
                sock.connect(unixsocket)
                sock.sendall(b"SHUTDOWN NOSAVE\r\n")
        except (OSError, TypeError):
            pass
        for _ in range(25):  # the daemon exits asynchronously
            if not _embedded_daemon_alive(db_path):
                return pid if pid is not None else -1
            time.sleep(0.2)
    if pid is not None and _pid_is_this_daemon(pid, unixsocket):
        for attempt in range(10):  # SIGTERM first, then SIGKILL
            try:
                os.kill(pid, signal.SIGTERM if attempt == 0 else signal.SIGKILL)
            except OSError:
                break
            time.sleep(0.2)
            if not _embedded_daemon_alive(db_path):
                break
    return pid if pid is not None else -1


class TestCliContext:
    def test_empty_graph_prints_empty_notice(self, db_env, capsys):
        """Empty graph → digest says memory is empty, exits 0."""
        rc = _run_context()
        assert rc == 0
        out = capsys.readouterr().out
        assert "no prior sessions" in out

    def test_empty_graph_notice_names_local_source(self, db_env, capsys):
        """#2209: the empty notice still names which memory is answering
        (local) — a hosted key must never flip the source invisibly."""
        rc = _run_context()
        assert rc == 0
        out = capsys.readouterr().out
        assert "no prior sessions" in out
        assert "Source: local" in out
        assert "hosted" not in out

    def test_with_points_prints_digest(self, db_env, capsys):
        """Points → digest includes 'Tortoise memory' header + decision line."""
        db_env._create_point(kind="decision", content="Use FalkorDB as primary graph store")
        db_env._create_point(kind="observation", content="Alpha in production")

        rc = _run_context()
        assert rc == 0
        out = capsys.readouterr().out
        assert "# Tortoise memory" in out
        assert "Use FalkorDB as primary graph store" in out
        assert "tortoise_search_knowledge" in out
        assert "tortoise_create_point" not in out
        assert "tortoise_suggest_entry_points" not in out

    def test_with_points_digest_header_names_local_source(self, db_env, capsys):
        """#2209: the digest header says which memory is answering — local
        mode prints '— local', never a silent hosted label."""
        db_env._create_point(kind="decision", content="Use FalkorDB as primary graph store")

        rc = _run_context()
        assert rc == 0
        out = capsys.readouterr().out
        assert "# Tortoise memory (from previous sessions) — local" in out
        assert "hosted" not in out

    def test_digest_omits_rule_noise_from_recent_points(self, db_env, capsys):
        """#2207: the session-start digest (session-start.sh → `tortoise
        context`) lists genuine recent decisions/claims only — markdown rule
        lines ('---', '*Gate: filed as child issue…') and list/config fragments
        never surface as 'recent decisions'."""
        db_env._create_point(kind="decision", content="We decided to adopt BSL 1.1 for the engine")
        db_env._create_point(kind="statement", content="---")
        db_env._create_point(kind="statement", content="*Gate: filed as child issue via "
                             "`issue-creation` — number recorded in the epic plan doc "
                             "(Stage 4).")
        db_env._create_point(kind="statement", content="| Trigger | Must invoke |")
        db_env._create_point(kind="statement", content="model: gpt-5")

        rc = _run_context()
        assert rc == 0
        out = capsys.readouterr().out
        # Genuine decision present, token intact.
        assert "We decided to adopt BSL 1.1 for the engine" in out
        # Rule/config noise absent from the digest body.
        assert "Gate:" not in out
        assert "| Trigger" not in out
        assert "model: gpt-5" not in out
        # '---' separators never appear as digest lines (only '-' bullets).
        assert "\n---\n" not in out
        print("PASS test_digest_omits_rule_noise_from_recent_points")

    def test_empty_prints_to_stdout_not_stderr(self, db_env, capsys):
        """Empty notice goes to stdout (so it's injected, not swallowed)."""
        _run_context()
        captured = capsys.readouterr()
        assert "no prior sessions" in captured.out
        assert "no prior sessions" not in captured.err


class TestContextSourceLabel:
    """#2209: _context_source_label derives the hosted header label from the
    resolved API URL (scheme/path stripped) — default Premise host, custom
    self-hosted URLs, and unparseable fallbacks."""

    def test_default_premise_host(self):
        from tortoise.__main__ import _context_source_label
        assert _context_source_label("https://api.premiselabs.co") == "hosted (api.premiselabs.co)"

    def test_custom_self_hosted_url_strips_scheme_and_path(self):
        from tortoise.__main__ import _context_source_label
        assert _context_source_label("https://tortoise.example.com/v1") == "hosted (tortoise.example.com)"
        assert _context_source_label("http://localhost:8080") == "hosted (localhost:8080)"

    def test_userinfo_stripped_from_netloc(self):
        """#2209 review P2: a credentialed api_url must never leak basic-auth
        userinfo into the digest header."""
        from tortoise.__main__ import _context_source_label
        assert _context_source_label("https://user:pass@api.premiselabs.co") == "hosted (api.premiselabs.co)"
        assert _context_source_label("https://u:p@host.example.com/v1") == "hosted (host.example.com)"

    def test_unparseable_url_falls_back_to_raw(self):
        from tortoise.__main__ import _context_source_label
        # urlsplit raises ValueError on a malformed IPv6 bracket — exercises
        # the except branch (a bare "not a url" never raises: spaces are
        # legal in netloc, so it takes the netloc branch above).
        assert _context_source_label("[::1") == "hosted ([::1)"
        assert _context_source_label("https://user:pass@[::1") == "hosted ([::1)"
        assert _context_source_label("") == "hosted"
        assert _context_source_label(None) == "hosted"


class TestCliOnboardDbTarget:
    """#705: the index step of `tortoise onboard` must receive the SAME DB
    target init resolved — embedded path (env or --path) or docker:// URI —
    and index failures must surface instead of a false 'Onboarding complete.'
    """

    @staticmethod
    def _stub_onboard(repo_root, index_rc=0):
        """Run _cmd_onboard with sub-steps stubbed; return (rc, idx_args)."""
        from tortoise import __main__ as m

        seen: dict = {}

        def fake_index(idx_args):
            seen["idx"] = idx_args
            return index_rc

        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor", return_value=0), \
             mock.patch("subprocess.run") as fake_run, \
             mock.patch.object(m, "_cmd_index_github", side_effect=fake_index):
            fake_run.return_value.returncode = 0  # git repo detected
            fake_run.return_value.stdout = str(repo_root)
            rc = m._cmd_onboard(mock.Mock(path=None, cmd="onboard"))
        return rc, seen["idx"]

    def test_a_mock_shaped_args_object_never_takes_the_harness_branch(
            self, tmp_path, monkeypatch):
        """#14607: `--harness` presence must NOT be inferred from a duck-typed args
        object.

        `argparse` always SETS `harness` (its default is `None`), but `mock.Mock()`
        FABRICATES every attribute it is asked for — so a bare truthiness test on
        `getattr(args, "harness", None)` is TRUE for an args object that never
        asked for the harness branch. Pre-fix that routed the graph-first flow into
        `_cmd_onboard_harness`, where `args.dir` was a Mock and `_Path(...)` raised
        `TypeError: argument should be a str or an os.PathLike object … not 'Mock'`
        — the 14 red arms in this class. This arm pins the ROUTING decision itself,
        so a re-introduced truthiness test reds here with a named cause instead of
        surfacing as a TypeError three calls deeper.
        """
        from tortoise import __main__ as m

        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "onboard.db"))
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        _delenv_falkordb(monkeypatch)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor", return_value=0), \
             mock.patch.object(m, "_cmd_onboard_harness") as harness_branch, \
             mock.patch("subprocess.run") as fake_run, \
             mock.patch.object(m, "_cmd_index_github", return_value=0):
            fake_run.return_value.returncode = 0
            fake_run.return_value.stdout = str(repo_root)
            m._cmd_onboard(mock.Mock(path=None, cmd="onboard"))

        harness_branch.assert_not_called()

    def test_a_real_harness_string_takes_the_harness_branch(self):
        """The other half of the pin: a REAL `--harness` string still routes.

        Without this, tightening the predicate to `False` would satisfy the arm
        above while silently dropping the #14607 feature.
        """
        from tortoise import __main__ as m

        with mock.patch.object(m, "_cmd_onboard_harness", return_value=7) \
                as harness_branch:
            rc = m._cmd_onboard(mock.Mock(path=None, cmd="onboard", harness="pi"))

        assert rc == 7
        harness_branch.assert_called_once()

    def test_index_receives_resolved_embedded_path(self, tmp_path, monkeypatch):
        """Embedded-only mode: index gets the TORTOISE_DB_PATH target — not the
        canonical ~/.tortoise default (#705 regression guard)."""
        db_path = str(tmp_path / "onboard.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        _delenv_falkordb(monkeypatch)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        rc, idx = self._stub_onboard(repo_root)

        assert rc == 0
        assert idx.url == str(repo_root)
        assert idx.db == db_path
        assert idx.db != "tortoise.db"  # never silently fall to the default
        # Issue 4 guard: every attr _cmd_index_github reads must be present.
        for attr in ("url", "branch", "background", "db"):
            assert hasattr(idx, attr)

    def test_index_receives_docker_uri(self, tmp_path, monkeypatch):
        """TORTOISE_DB_URI=docker:// selects URI mode for the index step."""
        uri = "docker://:pw@localhost:16379/tortoise"
        monkeypatch.setenv("TORTOISE_DB_URI", uri)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        rc, idx = self._stub_onboard(repo_root)

        assert rc == 0
        assert idx.db == uri

    def test_index_receives_rediss_uri(self, tmp_path, monkeypatch):
        """#715 P2 bug conf 65: rediss:// (documented TORTOISE_DB_URI scheme)
        must pass through _resolve_db_target as a URI — previously only
        docker:// was recognized, so rediss:// fell into the relative-path
        hard-reject with a misleading "Relative DB path 'rediss://...'
        rejected" error."""
        uri = "rediss://:pw@db.example.com:6379/tortoise"
        monkeypatch.setenv("TORTOISE_DB_URI", uri)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        rc, idx = self._stub_onboard(repo_root)

        assert rc == 0
        assert idx.db == uri  # passed through unchanged, never path-mangled

    def test_redis_uri_passes_resolve_db_target(self, monkeypatch):
        """redis:// (plain) is routed as a URI too — not treated as a path."""
        from tortoise.__main__ import _resolve_db_target
        uri = "redis://:pw@db.example.com:6379/tortoise"
        monkeypatch.setenv("TORTOISE_DB_URI", uri)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        assert _resolve_db_target(None) == uri

    def test_init_no_silent_fallback_when_rediss_target_down(self, monkeypatch, capsys):
        """conf 60 for rediss://: configured URI unreachable -> init fails
        loudly (rc 1), never silently falls back to embedded (split graph)."""
        monkeypatch.setenv("TORTOISE_DB_URI", "rediss://@127.0.0.1:1/tortoise")
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m

        rc = m._cmd_init(mock.Mock(path=None, cmd="init", yes=True, api_key=None))

        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert rc == 1
        assert "Embedded mode initialized" not in out
        assert "Traceback" not in out

    def test_init_embedded_success_carries_eval_note(self, monkeypatch, capsys, tmp_path):
        """#942: `tortoise init` on embedded labels the success line
        single-writer eval-only — the entry point the flipped docs push
        toward must never look first-class."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "init.db"))
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m

        rc = m._cmd_init(mock.Mock(
            path=None, cmd="init", yes=True, api_key=None, no_index=True))

        out = capsys.readouterr().out
        assert rc == 0
        assert "Embedded mode initialized" in out
        assert "single-writer, eval only" in out

    def test_init_embedded_default_prints_fallback_notice(self, monkeypatch, capsys, tmp_path):
        """#2200: with TORTOISE_DB_URI unset and no explicit --path /
        TORTOISE_DB_PATH, `tortoise init` lands on the canonical embedded
        default — it must print the embedded-fallback notice (eval-only
        fallback; supported path = docker compose up -d, quickstart Option A)
        instead of silently defaulting onto the eval-only engine."""
        # Point the canonical default at tmp so the run never touches a real
        # ~/.tortoise DB (DEFAULT_DB_PATH is resolved at call time).
        import tortoise.config as cfg
        default_db = str(tmp_path / "default.db")
        monkeypatch.setattr(cfg, "DEFAULT_DB_PATH", default_db)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m

        rc = m._cmd_init(mock.Mock(
            path=None, cmd="init", yes=True, api_key=None, no_index=True))

        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert rc == 0
        assert "Embedded mode initialized" in out
        # The #2200 fallback gate — wording pinned by the shared constant.
        assert "Embedded engine active" in out
        assert "eval-only fallback" in out
        assert "docker compose up -d" in out
        assert "quickstart-selfhosted Option A" in out
        # The init gate is stderr-only (stdout carries the machine-readable
        # init report; #942 EMBEDDED_EVAL_BANNER precedent).
        assert "Embedded engine active" in captured.err
        assert "Embedded engine active" not in captured.out

    def test_init_embedded_no_fallback_notice_when_uri_set_as_path(self, monkeypatch, capsys, tmp_path):
        """#2200 negative: a SET TORTOISE_DB_URI is an explicit choice even
        when it carries no supported scheme — resolve_db_path treats an
        absolute file path there as the embedded DB (backward compat), so the
        run honors a user-configured target: no 'TORTOISE_DB_URI is unset'
        fallback notice (that sentence would be a lie on this path)."""
        chosen = str(tmp_path / "via-uri.db")
        monkeypatch.setenv("TORTOISE_DB_URI", chosen)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m

        rc = m._cmd_init(mock.Mock(
            path=None, cmd="init", yes=True, api_key=None, no_index=True))

        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert rc == 0
        assert "Embedded mode initialized" in out
        assert "Embedded engine active" not in out  # explicit choice — no gate

    def test_init_explicit_embedded_path_no_fallback_notice(self, monkeypatch, capsys, tmp_path):
        """#2200 negative: an EXPLICIT embedded choice (TORTOISE_DB_PATH)
        keeps init's eval-only success label but does not fire the fallback
        gate — the user chose the embedded engine (quickstart Option C)."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "init.db"))
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m

        rc = m._cmd_init(mock.Mock(
            path=None, cmd="init", yes=True, api_key=None, no_index=True))

        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert rc == 0
        assert "Embedded mode initialized" in out
        assert "Embedded engine active" not in out  # no fallback gate — explicit choice

    def test_init_closes_the_embedded_daemon_it_opened(self, monkeypatch, tmp_path):
        """#4579: `tortoise init` closes the embedded clients it opens.

        `_cmd_init` is an in-process entry point (`_cmd_onboard` invokes it
        directly; agents/tests call `main(["init"])`) and it opens TWO
        clients on ONE embedded daemon — the reachability probe projection
        and the welcome-write `TortoiseSDK`. Left open, the #3653 co-tenant
        release path withdraws each `.tortoise-owners` record WITHOUT
        shutting the daemon down, so the daemon outlives the call
        uninstrumented with its registry data dir present — exactly the
        class #3767 deliberately refuses to fast-kill (the `test-slow (b)`
        red leg before this fix).

        The assertion pins the DAEMON, not merely the registry. redislite's
        `<db>.settings` registry is removed only by the client that STARTED
        the daemon, so registry-absence is order-dependent (an attaching
        client shuts the daemon down but leaves the registry behind). If the
        registry survives, a READABLE pid must be dead; a vanished pidfile is
        itself proof the daemon exited (Redis removes its own pidfile on
        graceful shutdown), so its absence is not the failure signal. Both
        close orders therefore pass, and the unfixed code fails on the
        positive assertion (no clean SAVE = no db file).
        """
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        db_path = str(tmp_path / "init-closed.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        _delenv_falkordb(monkeypatch)
        import gc

        from tortoise import __main__ as m

        # #4579: the leaked daemon (unfixed code) was reclaimed only by a GC
        # pass, and the projection/sdk wrappers are cyclic
        # (`_GuardedGraph._proj` back-ref), so a collection landing in this
        # window could SAVE-close the leak and let the mutation pass. Disable
        # GC across call+asserts so the explicit close is the ONLY thing that
        # can shut the daemon down — the pin is deterministic, not GC-timing
        # dependent.
        _gc_was_enabled = gc.isenabled()
        gc.disable()
        try:
            rc = m._cmd_init(mock.Mock(
                path=None, cmd="init", yes=True, api_key=None, no_index=True))
            assert rc == 0

            # POSITIVE: the clean close saved the RDB to the target path (init
            # does not flush it synchronously; the file appears on the SAVE
            # shutdown). With no close the file is absent while a live daemon
            # still holds the store, so this reds the mutation deterministically.
            assert os.path.exists(db_path), "init did not save the embedded db"

            # NEGATIVE: no LIVE daemon survives the call (see
            # `_embedded_daemon_alive` for why the DAEMON, not the registry,
            # is the subject). `_reclaim_leaked_daemon` is the subject of the
            # assertion so that a red pin reclaims what it reports.
            leaked_pid = _reclaim_leaked_daemon(db_path)
            assert leaked_pid is None, (
                f"init leaked its embedded redis-server (pid {leaked_pid}, "
                f"{db_path}, #4579): once the co-tenant release withdraws the "
                "owner record it becomes an uninstrumented, dir-present "
                "orphan the #3767 reaper refuses to fast-kill")
        finally:
            if _gc_was_enabled:
                gc.enable()

    def test_init_daemon_is_closed_when_subprocess_run_is_mocked(
            self, monkeypatch, tmp_path):
        """#4496: an embedded init inside a mocked `subprocess.run` still closes.

        Dozens of tests fake git detection with `mock.patch("subprocess.run")`
        — this file alone does it in ten places — and `_cmd_init`'s close asks
        the reaper whether a co-tenant still holds the daemon. That probe reads
        `ps`; under the mock its stdout is a MagicMock, and the unguarded parse
        raised `TypeError` out of `_process_start_time`, a helper whose
        contract is "epoch seconds, or None when undeterminable". The raise
        propagated through `_owner_records` into `cotenant_holds_server`,
        whose deliberate fail-closed `except Exception: return True` then
        reported a PHANTOM co-tenant: the last of init's two clients took the
        shared branch (pool disconnect only, no shutdown) and the daemon
        survived UNINSTRUMENTED with its data dir present — the exact
        `candidate / path_based=False / unattributed=True / dir_missing=False`
        shape `test-slow (b)` reports at threshold 0, and the class #3767
        deliberately refuses to fast-kill.

        The leak is ORDER-DEPENDENT, which is why the LEG was the
        reproduction and a single file was not: `record_owner` resolves our
        own pid's start time at most ONCE per process (`_own_start_cache`),
        so only a re-run with that cache already warm stamps a REAL start —
        and only a real stamp makes `_owner_records` consult `ps` at close
        time. An "unknown" stamp short-circuits to the pid-liveness arm and
        never reaches the parser. Warm the cache explicitly so the pin does
        not depend on which tests ran first.

        `subprocess.run` stays mocked across the whole call, because the close
        runs inside `_cmd_init` — before the caller's `with` block exits. That
        is the real sequence the leg exercises.
        """
        import gc
        import time

        from tortoise import __main__ as m
        from tortoise import embedded_lifecycle as el
        from tortoise import embedded_reaper as R

        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        db_path = str(tmp_path / "init-under-mock.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        # The full-run condition: a prior test already resolved our start.
        monkeypatch.setitem(el._own_start_cache, os.getpid(), time.time())
        # …and the per-sweep ps cache must not answer for our pid either, or
        # `_process_start_time` would return the cached float and never parse.
        monkeypatch.delitem(R._PROC_INFO_CACHE, os.getpid(), raising=False)

        # Same GC-independence as the sibling pin: the wrappers are cyclic, so
        # a collection landing in this window could SAVE-close the daemon and
        # let an unfixed build pass. The explicit close must be the only seam.
        gc_was_enabled = gc.isenabled()
        gc.disable()
        try:
            with mock.patch("subprocess.run") as fake_run:
                fake_run.return_value.returncode = 1  # not a git repo
                rc = m._cmd_init(mock.Mock(
                    path=None, cmd="init", yes=True, api_key=None,
                    no_index=True))
            assert rc == 0
        finally:
            if gc_was_enabled:
                gc.enable()

        leaked_pid = _reclaim_leaked_daemon(db_path)
        assert leaked_pid is None, (
            f"init leaked its embedded redis-server (pid {leaked_pid}, "
            "#4496) under a mocked subprocess.run: the reaper's ps probe "
            "raised, cotenant_holds_server read that as a co-tenant, and the "
            "last client declined the shutdown — leaving an uninstrumented, "
            "dir-present orphan the #3767 reaper refuses to fast-kill")

    @pytest.mark.parametrize("exc", [ImportError, RuntimeError])
    def test_init_releases_the_probe_when_a_later_step_raises(
            self, monkeypatch, tmp_path, exc):
        """#4579: a failure raised AFTER the probe binds still releases it.

        Both embedded error arms are pinned. An `ImportError` from a statement
        that runs after `_proj = FalkorProjection(db_path)` (`_proj.g.query`,
        the `_mark_embedded_opened` import, the fallback-notice import) lands
        in the `except ImportError` arm, declared BEFORE `except Exception`;
        any other exception (`RuntimeError` here) lands in the
        `except Exception` arm. Either way the probe must be closed, or the
        cyclic probe outlives the call and its daemon is left uninstrumented
        with its data dir present — exactly the class #3767 refuses to
        fast-kill. The SDK mark is forced to raise so both arms are exercised
        deterministically.

        GC is disabled so the release is attributable to the explicit close,
        not to a `weakref.finalize` GC-close.
        """
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        db_path = str(tmp_path / "init-mark-error.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        _delenv_falkordb(monkeypatch)

        import gc

        import tortoise.sdk as _sdk

        def _boom(_path):
            raise exc("simulated failure after the probe bound")

        monkeypatch.setattr(_sdk, "_mark_embedded_opened", _boom)

        from tortoise import __main__ as m

        _gc_was_enabled = gc.isenabled()
        gc.disable()
        try:
            rc = m._cmd_init(mock.Mock(
                path=None, cmd="init", yes=True, api_key=None, no_index=True))
            assert rc == 1

            # The probe was released on the error return: no LIVE daemon may
            # survive it. Same order-independent daemon pin as the success-path
            # test above (a vanished pidfile is proof the daemon exited).
            leaked_pid = _reclaim_leaked_daemon(db_path)
            assert leaked_pid is None, (
                f"init leaked its embedded redis-server (pid {leaked_pid}, "
                f"{db_path}) on an error return that followed the probe bind "
                "(#4579)")
        finally:
            if _gc_was_enabled:
                gc.enable()

    def test_init_releases_daemon_when_constructor_health_check_raises(
            self, monkeypatch, tmp_path):
        from tortoise import __main__ as m
        from tortoise.projection import FalkorProjection

        db_path = str(tmp_path / "init-constructor-error.db")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        _delenv_falkordb(monkeypatch)

        opened = []

        def failed_probe(projection):
            # Retain the partial projection so GC cannot provide the cleanup.
            opened.append(projection)
            return False

        monkeypatch.setattr(FalkorProjection, "_probe_ok", failed_probe)
        try:
            rc = m._cmd_init(mock.Mock(
                path=None, cmd="init", yes=True, api_key=None, no_index=True))
            assert rc == 1
            assert opened, "the embedded client must reach its health check"
            assert _reclaim_leaked_daemon(db_path) is None
        finally:
            for projection in opened:
                projection.close()

    @pytest.mark.parametrize("exc", [ImportError, RuntimeError])
    def test_init_closes_the_uri_probe_on_a_connect_error(self, monkeypatch, exc):
        """#4579: the URI-mode probe is released on both error returns.

        URI mode has no local daemon, so the pin is the probe's `close()` —
        dropping either `_close_probe()` call there would leak the client
        connection. `FalkorProjection.from_uri` is faked so no server is
        needed and the post-bind query can raise on demand.
        """
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:16399/uri_probe")
        _delenv_falkordb(monkeypatch)

        import tortoise.projection as _proj_mod

        closed = []

        class _FakeProbe:
            def __init__(self):
                self.g = mock.Mock()

            def close(self):
                closed.append(True)

        def _from_uri(_target):
            probe = _FakeProbe()

            def _raise(*_a, **_kw):
                raise exc("simulated connect failure")

            probe.g.query = _raise
            return probe

        monkeypatch.setattr(
            _proj_mod, "FalkorProjection", mock.Mock(from_uri=_from_uri))

        from tortoise import __main__ as m

        rc = m._cmd_init(mock.Mock(
            path=None, cmd="init", yes=True, api_key=None, no_index=True))
        assert rc == 1
        assert closed == [True], (
            "the URI probe was not released on the error return (#4579)")

    def test_onboard_completion_gates_embedded_default(self, tmp_path, monkeypatch, capsys):
        """#2200: the `tortoise onboard` wizard completion must gate the
        canonical embedded default too — a no-Docker run never reaches
        'Onboarding complete.' reading as a durable setup. (index finds no
        git repo / no markdown in tmp_path, so only init+doctor run.)

        The init stub mirrors production's side effect: init's embedded
        branch RECORDS the resolved path via os.environ.setdefault
        (TORTOISE_DB_PATH) after gating (#715 conf 60) — the completion gate
        must still fire (it snapshots the user's explicit choice before
        init runs), or a real no-Docker onboard would never carry the gate.
        """
        import os as _os

        import tortoise.config as cfg
        default_db = str(tmp_path / "default.db")
        monkeypatch.setattr(cfg, "DEFAULT_DB_PATH", default_db)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m

        def fake_init(args):
            # Production _cmd_init embedded side effect: record the resolved
            # path in the env AFTER its own gate (setdefault is a no-op if
            # the user already chose a TORTOISE_DB_PATH).
            _os.environ.setdefault("TORTOISE_DB_PATH", default_db)
            seen["init_ns"] = args
            return 0

        seen: dict = {}
        with mock.patch.object(m, "_cmd_init", side_effect=fake_init), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor", return_value=0), \
             mock.patch("subprocess.run") as fake_run:
            fake_run.return_value.returncode = 1  # not a git repo
            rc = m._cmd_onboard(mock.Mock(path=None, cmd="onboard"))

        out = capsys.readouterr().out
        assert rc == 0
        assert "Onboarding complete." in out
        # init was invoked with the wizard's in-process marker so its own gate
        # stays silent (the completion gate below is the ONE loud gate).
        assert getattr(seen["init_ns"], "from_onboard", False) is True
        # Wizard completion carries the fallback gate (never a silent durable
        # claim on the eval-only engine) even after init recorded the path.
        assert "Embedded engine active" in out
        assert "eval-only fallback" in out
        assert "docker compose up -d" in out
        assert "quickstart-selfhosted Option A" in out

    def test_onboard_real_init_prints_fallback_notice_once(self, tmp_path, monkeypatch, capsys):
        """#2200: a REAL no-Docker onboard run (production path — init is NOT
        stubbed) prints the fallback notice exactly ONCE. init's in-process
        gate is suppressed (from_onboard=True), so the wizard's completion
        gate next to 'Onboarding complete.' is the single loud gate — never a
        duplicated wall of text mid-flow (review F2)."""
        import tortoise.config as cfg
        default_db = str(tmp_path / "default.db")
        monkeypatch.setattr(cfg, "DEFAULT_DB_PATH", default_db)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m

        with mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor", return_value=0), \
             mock.patch("subprocess.run") as fake_run:
            fake_run.return_value.returncode = 1  # not a git repo
            rc = m._cmd_onboard(mock.Mock(path=None, cmd="onboard"))

        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert rc == 0
        assert "Onboarding complete." in out
        assert out.count("Embedded engine active") == 1
        assert "Embedded engine active" in captured.out  # completion gate
        assert "Embedded engine active" not in captured.err  # init gate suppressed

    def test_onboard_completion_skips_gate_when_db_path_user_set(self, tmp_path, monkeypatch, capsys):
        """#2200 negative: a user who EXPLICITLY set TORTOISE_DB_PATH before
        onboard (quickstart Option C embedded) keeps init's eval-only success
        label but never sees the completion fallback gate — they chose the
        embedded engine. Covers the env-snapshot branch of the gate."""
        import tortoise.config as cfg
        default_db = str(tmp_path / "default.db")
        monkeypatch.setattr(cfg, "DEFAULT_DB_PATH", default_db)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "chosen.db"))
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m

        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor", return_value=0), \
             mock.patch("subprocess.run") as fake_run:
            fake_run.return_value.returncode = 1  # not a git repo
            rc = m._cmd_onboard(mock.Mock(path=None, cmd="onboard"))

        out = capsys.readouterr().out
        assert rc == 0
        assert "Onboarding complete." in out
        assert "Embedded engine active" not in out  # explicit choice — no gate
    def test_init_status_failure_never_prints_points_placeholder(self, monkeypatch, capsys, tmp_path):
        """#2210: when the post-init status read fails, `tortoise init` must
        not print 'Points: ?' (a placeholder the user can't act on) — it
        prints a real count on success and an actionable note on failure."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "init-fail.db"))
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m
        from tortoise.sdk import TortoiseSDK as _SDK

        def _boom(self, *args, **kwargs):
            raise RuntimeError("status read failed")

        # #11609: `TortoiseSDK.status` retired into `graph_overview(section='status')`,
        # which is the call `_cmd_init` makes.
        monkeypatch.setattr(_SDK, "graph_overview", _boom)
        rc = m._cmd_init(mock.Mock(
            path=None, cmd="init", yes=True, api_key=None, no_index=True))

        out = capsys.readouterr().out
        assert rc == 0
        assert "Graph: tortoise" in out
        assert "Points: ?" not in out
        assert "unavailable" in out  # actionable note, never a fake count

    def test_init_success_prints_real_point_count(self, monkeypatch, capsys, tmp_path):
        """#2210: on success `tortoise init` prints the REAL graph point
        count from sdk.status() (the welcome Point exists -> >= 1)."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "init-ok.db"))
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m

        rc = m._cmd_init(mock.Mock(
            path=None, cmd="init", yes=True, api_key=None, no_index=True))

        out = capsys.readouterr().out
        assert rc == 0
        assert "Points: ?" not in out
        assert re.search(r"Points: \d+", out), out

    def test_falkordb_env_honored_as_docker_uri(self, monkeypatch, capsys):
        """#715 P2 conf 55: legacy FALKORDB_* trio (still in .env.example,
        still probed by doctor) set without TORTOISE_DB_URI must be HONORED
        as a docker:// URI matching doctor semantics — not silently dropped,
        which would switch Docker->embedded on upgrade with no warning."""
        from tortoise.__main__ import _resolve_db_target
        monkeypatch.setenv("FALKORDB_HOST", "db.internal")
        monkeypatch.setenv("FALKORDB_PORT", "6380")
        monkeypatch.setenv("FALKORDB_PASSWORD", "secret")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)

        target = _resolve_db_target(None)

        assert target == "docker://:secret@db.internal:6380/tortoise"
        out = capsys.readouterr().out
        assert "legacy" in out and "FALKORDB" in out  # loud, not silent

    def test_falkordb_env_alone_password_defaults(self, monkeypatch):
        """Partial trio (password only) still honored — host/port default like
        _cmd_doctor (localhost:16379)."""
        from tortoise.__main__ import _resolve_db_target
        monkeypatch.setenv("FALKORDB_PASSWORD", "s3cret")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        monkeypatch.delenv("FALKORDB_HOST", raising=False)
        monkeypatch.delenv("FALKORDB_PORT", raising=False)

        assert _resolve_db_target(None) == "docker://:s3cret@localhost:16379/tortoise"

    def test_falkordb_env_invalid_port_loud_error(self, monkeypatch):
        """Invalid FALKORDB_PORT raises ValueError with a clear message
        (matches pre-#705 init's loud failure, never a silent fallback)."""
        from tortoise.__main__ import _resolve_db_target
        monkeypatch.setenv("FALKORDB_HOST", "localhost")
        monkeypatch.setenv("FALKORDB_PORT", "not-a-port")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)

        with pytest.raises(ValueError, match="FALKORDB_PORT"):
            _resolve_db_target(None)

    def test_falkordb_env_unset_keeps_embedded_default(self, monkeypatch):
        """Clean env (no FALKORDB_*) keeps the embedded default — legacy
        honoring must NOT force docker://localhost on users with no config."""
        from tortoise.__main__ import _resolve_db_target
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)

        # Oracle = the import-time-cached constant production actually uses
        # (tortoise.config.DEFAULT_DB_PATH); a runtime os.path.expanduser
        # would read the D9-patched HOME and mismatch (#1708).
        from tortoise.config import DEFAULT_DB_PATH

        assert _resolve_db_target(None) == DEFAULT_DB_PATH

    def test_explicit_path_beats_env(self, tmp_path, monkeypatch):
        """onboard --path /custom.db must win over TORTOISE_DB_PATH (#715 bug:
        index silently targeted the default instead of --path)."""
        explicit = str(tmp_path / "explicit.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "env.db"))
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        from tortoise import __main__ as m

        seen: dict = {}
        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor", return_value=0), \
             mock.patch("subprocess.run") as fake_run, \
             mock.patch.object(m, "_cmd_index_github",
                               side_effect=lambda a: seen.update(idx=a) or 0):
            fake_run.return_value.returncode = 0
            fake_run.return_value.stdout = str(repo_root)
            rc = m._cmd_onboard(mock.Mock(path=explicit, cmd="onboard"))

        assert rc == 0
        assert seen["idx"].db == explicit

    def test_index_failure_surfaces_rc(self, tmp_path, monkeypatch, capsys):
        """Graceful index failure must exit non-zero, not claim success."""
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "onboard.db"))
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        _delenv_falkordb(monkeypatch)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        rc, _ = self._stub_onboard(repo_root, index_rc=1)
        out = capsys.readouterr().out

        assert rc == 1
        assert "Index failed" in out
        assert "Onboarding complete." not in out

    def test_onboard_forwards_path_to_doctor(self, tmp_path, monkeypatch):
        """#720 conf 80: Step 5 must pass onboard's resolved target into
        doctor — `onboard --path X` health-checks X (same graph onboard
        wrote to), never the default graph."""
        db_path = str(tmp_path / "explicit.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "env.db"))
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        from tortoise import __main__ as m

        seen: dict = {}
        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor",
                               side_effect=lambda a: seen.update(doctor=a) or 0), \
             mock.patch("subprocess.run") as fake_run, \
             mock.patch.object(m, "_cmd_index_github",
                               side_effect=lambda a: seen.update(idx=a) or 0):
            fake_run.return_value.returncode = 0
            fake_run.return_value.stdout = str(repo_root)
            rc = m._cmd_onboard(mock.Mock(path=db_path, cmd="onboard"))

        assert rc == 0
        doctor = seen["doctor"]
        assert doctor.path == db_path  # --path forwarded, not the default
        assert doctor.db is None

    def test_onboard_forwards_uri_to_doctor(self, tmp_path, monkeypatch):
        """#720 conf 80: URI targets are forwarded to doctor via args.db."""
        uri = "docker://:pw@localhost:16379/tortoise"
        monkeypatch.setenv("TORTOISE_DB_URI", uri)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        from tortoise import __main__ as m

        seen: dict = {}
        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor",
                               side_effect=lambda a: seen.update(doctor=a) or 0), \
             mock.patch("subprocess.run") as fake_run, \
             mock.patch.object(m, "_cmd_index_github",
                               side_effect=lambda a: seen.update(idx=a) or 0):
            fake_run.return_value.returncode = 0
            fake_run.return_value.stdout = str(repo_root)
            rc = m._cmd_onboard(mock.Mock(path=None, cmd="onboard", offline=True))

        assert rc == 0
        doctor = seen["doctor"]
        assert doctor.db == uri
        assert doctor.path is None
        # #11912 review: `offline` must be forwarded on THIS branch too — the
        # docker lane every `docker://` user takes. Without this assertion the
        # forwarding at the `is_db_uri(...)` arm could be deleted with the suite
        # green (the path-only test below never reaches it).
        assert doctor.offline is True

    def test_onboard_forwards_offline_to_doctor(self, tmp_path, monkeypatch):
        """#11912: `onboard --offline` must reach the doctor it calls.

        `docs/quickstart-cloud.md` advertises `--offline` as the answer for a
        proxy or an air-gapped runner, and step 5 of the wizard is `doctor` —
        the one step that now dials. Without this forwarding the promise is
        false for the wizard, which is the FIRST command a new user runs: a
        credential-bearing box behind a blackholing proxy would pay the hosted
        block's whole timeout budget at its last onboarding step.
        """
        _delenv_falkordb(monkeypatch)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        from tortoise import __main__ as m

        seen: dict = {}
        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor",
                               side_effect=lambda a: seen.update(doctor=a) or 0), \
             mock.patch("subprocess.run") as fake_run, \
             mock.patch.object(m, "_cmd_index_github",
                               side_effect=lambda a: seen.update(idx=a) or 0):
            fake_run.return_value.returncode = 0
            fake_run.return_value.stdout = str(repo_root)
            m._cmd_onboard(mock.Mock(path=None, cmd="onboard", offline=True))

        # A real bool, not the Mock: `_cmd_doctor` reads it with getattr and a
        # truthy non-bool would silently enable the flag for every caller.
        assert seen["doctor"].offline is True

    def _onboard_doctor_args(self, m, tmp_path, monkeypatch, args):
        """Run `_cmd_onboard` with step 5 stubbed; return the doctor Namespace."""
        _delenv_falkordb(monkeypatch)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        repo_root = tmp_path / "repo-default"
        repo_root.mkdir(exist_ok=True)
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        seen: dict = {}
        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor",
                               side_effect=lambda a: seen.update(doctor=a) or 0), \
             mock.patch("subprocess.run") as fake_run, \
             mock.patch.object(m, "_cmd_index_github",
                               side_effect=lambda a: seen.update(idx=a) or 0):
            fake_run.return_value.returncode = 0
            fake_run.return_value.stdout = str(repo_root)
            m._cmd_onboard(args)
        return seen["doctor"]

    def test_onboard_forwards_offline_as_a_real_bool(self, tmp_path, monkeypatch):
        """`onboard` must hand `doctor` a BOOL, not whatever `args` carried.

        #11912's whole point is that the onboarding completion gate must not
        certify a dead credential, so the DEFAULT has to be the probe — and
        `bool(...)` is what makes "absent" mean dial rather than "off" (a bare
        `getattr` hands on a truthy `Mock`/`1`, and the mutated value is what
        these assertions catch: `is` compares identity, not truthiness).
        """
        from tortoise import __main__ as m

        truthy = self._onboard_doctor_args(
            m, tmp_path, monkeypatch,
            mock.Mock(path=None, cmd="onboard", offline=1))
        assert truthy.offline is True

        falsy = self._onboard_doctor_args(
            m, tmp_path, monkeypatch,
            mock.Mock(path=None, cmd="onboard", offline=0))
        assert falsy.offline is False

    def test_onboard_tolerates_an_args_object_without_offline(self, tmp_path, monkeypatch):
        """An args object with NO `offline` attribute means DIAL, not skip.

        `_cmd_doctor` tolerates a bare `Namespace(cmd="doctor")` (#703), and a
        caller of that shape must keep the hosted probe ON — silently turning it
        off is the completion-gate regression #11912 exists to prevent.
        """
        from tortoise import __main__ as m

        args = mock.Mock(spec=["path", "cmd"], path=None, cmd="onboard")
        assert self._onboard_doctor_args(m, tmp_path, monkeypatch, args).offline is False

    def test_the_onboard_parser_itself_accepts_offline(self, tmp_path, monkeypatch):
        """`tortoise onboard --offline` must PARSE — the docs tell users to run it.

        Every assertion above builds the args object by hand, so nothing pinned
        the parser: deleting the `onboard.add_argument("--offline", …)` block
        left the suite green while `tortoise onboard --offline` — the exact
        command `docs/quickstart-selfhosted.md` now recommends — dies with
        "unrecognized arguments". This drives the real entry point instead.
        """
        _delenv_falkordb(monkeypatch)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "onboard-parse.db"))
        repo_root = tmp_path / "repo-parse"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        from tortoise import __main__ as m

        seen: dict = {}
        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor",
                               side_effect=lambda a: seen.update(doctor=a) or 0), \
             mock.patch("subprocess.run") as fake_run, \
             mock.patch.object(m, "_cmd_index_github",
                               side_effect=lambda a: seen.update(idx=a) or 0):
            fake_run.return_value.returncode = 0
            fake_run.return_value.stdout = str(repo_root)
            rc = m.main(["onboard", "--offline"])

        assert rc == 0
        assert seen["doctor"].offline is True

    def test_onboard_relative_path_clean_error(self, capsys):
        """onboard --path rel.db must fail cleanly at init (rc 1, no
        traceback, index never called) — #715: resolve_db_path's _abs
        hard-reject was unguarded at the index call site and tracebacked."""
        from tortoise import __main__ as m

        with mock.patch.object(m, "_cmd_index_github") as fake_index:
            rc = m._cmd_onboard(mock.Mock(path="rel.db", cmd="onboard"))

        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert rc == 1
        assert "Relative DB path" in out
        assert "Traceback" not in out
        fake_index.assert_not_called()

    def test_init_no_silent_fallback_when_docker_target_down(self, monkeypatch, capsys):
        """conf 60: with TORTOISE_DB_URI=docker:// configured but unreachable,
        init must fail loudly (rc 1) — NOT silently fall back to the embedded
        default, which would split the graph from the index step (init writes
        embedded, index writes the remote URI)."""
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://@127.0.0.1:1/tortoise")
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        from tortoise import __main__ as m

        rc = m._cmd_init(mock.Mock(path=None, cmd="init", yes=True, api_key=None))

        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert rc == 1
        assert "Embedded mode initialized" not in out
        assert "Traceback" not in out

    def test_init_background_spawn_carries_resolved_db(self, tmp_path, monkeypatch):
        """conf 75: init --yes's background index spawn must carry the resolved
        --db target. index's --db is argparse-required, so an env-only spawn
        dies before resolving anything and "Indexing in background" would be
        a lie — the child would never index."""
        db_path = str(tmp_path / "init.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        _delenv_falkordb(monkeypatch)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        from tortoise import __main__ as m

        with mock.patch("subprocess.run") as fake_run, \
             mock.patch("subprocess.Popen") as fake_popen, \
             mock.patch("tortoise.projection.FalkorProjection"), \
             mock.patch("tortoise.sdk.TortoiseSDK") as fake_sdk:
            fake_run.return_value.returncode = 0  # git repo detected
            fake_run.return_value.stdout = str(repo_root)
            # #11609: `TortoiseSDK.status` retired into
            # `graph_overview(section="status")`, which is the call `_cmd_init`
            # actually makes — the old `status` stub configured a name the code
            # no longer reads.
            fake_sdk.return_value.graph_overview.return_value = {"counts": {"Point": 1}}
            rc = m._cmd_init(mock.Mock(path=None, cmd="init", yes=True, api_key=None))

        assert rc == 0
        assert fake_popen.called
        args = fake_popen.call_args.args[0]
        # spawn is: python -m tortoise index github <repo> --db <target>
        assert args[:3] == [sys.executable, "-m", "tortoise"]
        assert args[-4] == "github"
        assert "--db" in args
        assert args[args.index("--db") + 1] == db_path
        assert args[-1] != "tortoise.db"  # never the canonical default

    def test_init_prompted_spawn_carries_resolved_db(self, tmp_path, monkeypatch):
        """conf 75: the interactive (non --yes) init path's background spawn
        must carry --db too — same argparse-required failure otherwise."""
        db_path = str(tmp_path / "init.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        _delenv_falkordb(monkeypatch)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        from tortoise import __main__ as m

        with mock.patch("subprocess.run") as fake_run, \
             mock.patch("subprocess.Popen") as fake_popen, \
             mock.patch("tortoise.projection.FalkorProjection"), \
             mock.patch("tortoise.sdk.TortoiseSDK") as fake_sdk, \
             mock.patch("builtins.input", return_value="y"):
            fake_run.return_value.returncode = 0
            fake_run.return_value.stdout = str(repo_root)
            # #11609: `TortoiseSDK.status` retired into
            # `graph_overview(section="status")`, which is the call `_cmd_init`
            # actually makes — the old `status` stub configured a name the code
            # no longer reads.
            fake_sdk.return_value.graph_overview.return_value = {"counts": {"Point": 1}}
            rc = m._cmd_init(mock.Mock(path=None, cmd="init", yes=False, api_key=None))

        assert rc == 0
        assert fake_popen.called
        args = fake_popen.call_args.args[0]
        assert args[:3] == [sys.executable, "-m", "tortoise"]
        assert "--db" in args
        assert args[args.index("--db") + 1] == db_path


class TestCliSecurityAndIndex:
    """#715 P1/P2 fixes: password hygiene in warnings/argv, blank
    FALKORDB_* guard, single-index onboard, and URI routing parity for
    decide/list-kinds/list-sources."""

    @staticmethod
    def _fake_pipeline_module(monkeypatch):
        """The real tortoise.extraction_pipeline does not exist (#713) — for
        code paths AFTER the guarded import we need to fake it in sys.modules."""
        import types
        fake = types.ModuleType("tortoise.extraction_pipeline")

        class ExtractionPipeline:
            def __init__(self, *a, **k):
                pass

            def process_file(self, fp, api):
                return {"points": 1, "operators": 0, "documentKind": "md"}

        fake.ExtractionPipeline = ExtractionPipeline
        monkeypatch.setitem(sys.modules, "tortoise.extraction_pipeline", fake)

    # ── Fix 2 (P2): FALKORDB_* warning masks the password ──

    def test_falkordb_warning_masks_password(self, monkeypatch, capsys):
        """#715 P2 conf 95: the legacy FALKORDB_* warning must print a masked
        URI (docker://:***@host) — never the raw password."""
        from tortoise.__main__ import _resolve_db_target
        monkeypatch.setenv("FALKORDB_HOST", "db.internal")
        monkeypatch.setenv("FALKORDB_PORT", "6380")
        monkeypatch.setenv("FALKORDB_PASSWORD", "s3cret-hunter2")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)

        target = _resolve_db_target(None)

        # the RETURNED URI keeps the real password (used to connect)…
        assert target == "docker://:s3cret-hunter2@db.internal:6380/tortoise"
        # …but the printed warning never leaks it.
        out = capsys.readouterr().out
        assert ":***@" in out
        assert "s3cret-hunter2" not in out

    # ── Fix 5 (P2): blank FALKORDB_* counts as unset ──

    def test_falkordb_blank_values_treated_as_unset(self, monkeypatch):
        """#715 P2 conf 68: FALKORDB_PORT='' (and friends) count as UNSET —
        no int('') crash; a clean trio keeps the embedded default."""
        from tortoise.__main__ import _resolve_db_target
        monkeypatch.setenv("FALKORDB_HOST", "")
        monkeypatch.setenv("FALKORDB_PORT", "")
        monkeypatch.setenv("FALKORDB_PASSWORD", "")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)

        # Oracle = the import-time-cached constant production actually uses
        # (tortoise.config.DEFAULT_DB_PATH); a runtime os.path.expanduser
        # would read the D9-patched HOME and mismatch (#1708).
        from tortoise.config import DEFAULT_DB_PATH

        assert _resolve_db_target(None) == DEFAULT_DB_PATH

        # Mixed: host set, PORT blank → legacy honored with default port,
        # no int('') ValueError.
        monkeypatch.setenv("FALKORDB_HOST", "db.internal")
        assert _resolve_db_target(None) == "docker://:@db.internal:16379/tortoise"

    # ── Fix 3 (P2): password-bearing targets go via env, never argv ──

    def test_init_spawn_uri_password_uses_env_not_argv(self, tmp_path, monkeypatch):
        """#715 P2 conf 85: with a password-bearing TORTOISE_DB_URI, init's
        background index spawn must NOT carry --db in argv (ps leak) — the
        child gets TORTOISE_DB_URI via env instead."""
        uri = "docker://:hunter2@localhost:16379/tortoise"
        monkeypatch.setenv("TORTOISE_DB_URI", uri)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        from tortoise import __main__ as m

        with mock.patch("subprocess.run") as fake_run, \
             mock.patch("subprocess.Popen") as fake_popen, \
             mock.patch("tortoise.projection.FalkorProjection"), \
             mock.patch("tortoise.sdk.TortoiseSDK") as fake_sdk:
            fake_run.return_value.returncode = 0  # git repo detected
            fake_run.return_value.stdout = str(repo_root)
            # #11609: `TortoiseSDK.status` retired into
            # `graph_overview(section="status")`, which is the call `_cmd_init`
            # actually makes — the old `status` stub configured a name the code
            # no longer reads.
            fake_sdk.return_value.graph_overview.return_value = {"counts": {"Point": 1}}
            rc = m._cmd_init(mock.Mock(path=None, cmd="init", yes=True,
                                       api_key=None))

        assert rc == 0
        assert fake_popen.called
        argv = fake_popen.call_args.args[0]
        assert "--db" not in argv  # secret never in argv
        env = fake_popen.call_args.kwargs.get("env") or {}
        assert env.get("TORTOISE_DB_URI") == uri

    # ── Fix 4 (P2): index github --background re-spawn carries the target ──

    def test_index_github_background_respawn_carries_db(self, tmp_path, monkeypatch):
        """#715 P2 conf 90: `index github --background` re-spawn must pass the
        resolved DB target to the child (was omitted entirely → child could
        index a different store)."""
        from tortoise import __main__ as m
        self._fake_pipeline_module(monkeypatch)
        db_path = str(tmp_path / "idx.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        _delenv_falkordb(monkeypatch)

        with mock.patch("subprocess.Popen") as fake_popen:
            rc = m._cmd_index_github(mock.Mock(
                url="https://github.com/daniel-ospina/tortoise",
                branch="main", background=True, db=None))

        assert rc == 0
        assert fake_popen.called
        argv = fake_popen.call_args.args[0]
        assert "--db" in argv
        assert argv[argv.index("--db") + 1] == db_path
        assert fake_popen.call_args.kwargs.get("env") is None

    def test_index_github_background_respawn_password_env(self, monkeypatch):
        """#715 P2 conf 85+90: password-bearing URI → the background re-spawn
        hands TORTOISE_DB_URI via env, never --db argv."""
        from tortoise import __main__ as m
        self._fake_pipeline_module(monkeypatch)
        uri = "redis://:hunter2@db.example.com:6379/tortoise"
        monkeypatch.setenv("TORTOISE_DB_URI", uri)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)

        with mock.patch("subprocess.Popen") as fake_popen:
            rc = m._cmd_index_github(mock.Mock(
                url="https://github.com/daniel-ospina/tortoise",
                branch="main", background=True, db=None))

        assert rc == 0
        assert fake_popen.called
        argv = fake_popen.call_args.args[0]
        assert "--db" not in argv
        env = fake_popen.call_args.kwargs.get("env") or {}
        assert env.get("TORTOISE_DB_URI") == uri

    def test_uri_has_password_requires_userinfo(self):
        """#715 P2 conf 75: a URI without `@` in its authority has no
        userinfo and therefore no password — docker://host:6379/db's ":6379"
        is a host:port, not a credential. Only userinfo-bearing URIs
        (:pw@ or user:pw@) classify as password-bearing."""
        from tortoise.__main__ import _uri_has_password

        # No `@` → no userinfo → NOT password-bearing (previously True: the
        # ":6379" host:port was misread as a credential, routing the target
        # to the env handoff instead of the documented --db argv branch).
        assert _uri_has_password("docker://host:6379/db") is False
        assert _uri_has_password("redis://db.example.com:6379/tortoise") is False
        assert _uri_has_password("rediss://db.example.com/tortoise") is False

        # Userinfo with a password → password-bearing.
        assert _uri_has_password("docker://:pass@host:6379/db") is True
        assert _uri_has_password("docker://user:pass@host") is True
        assert _uri_has_password("redis://:hunter2@db.example.com:6379/tortoise") is True

        # Userinfo WITHOUT a password → not password-bearing.
        assert _uri_has_password("docker://user@host:6379/db") is False

        # Non-URI targets are never password-bearing.
        assert _uri_has_password("/abs/path/tortoise.db") is False
        assert _uri_has_password("~/.tortoise/tortoise.db") is False

    # ── Fix 7 (P2): onboard indexes exactly once ──

    def test_onboard_indexes_once(self, tmp_path, monkeypatch):
        """#715 P2 conf 70: onboard must index exactly ONCE (inline step 3) —
        init is invoked with no_index=True so its background auto-index spawn
        never fires (previously: double index of the same repo)."""
        db_path = str(tmp_path / "onboard.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        _delenv_falkordb(monkeypatch)
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("# readme", encoding="utf-8")

        from tortoise import __main__ as m
        seen = {"init_args": None, "index_calls": 0}

        def fake_init(a):
            seen["init_args"] = a
            return 0

        with mock.patch.object(m, "_cmd_init", side_effect=fake_init), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor", return_value=0), \
             mock.patch("subprocess.run") as fake_run, \
             mock.patch.object(
                 m, "_cmd_index_github",
                 side_effect=lambda a: seen.__setitem__(
                     "index_calls", seen["index_calls"] + 1) or 0):
            fake_run.return_value.returncode = 0  # git repo detected
            fake_run.return_value.stdout = str(repo_root)
            rc = m._cmd_onboard(mock.Mock(path=None, cmd="onboard"))

        assert rc == 0
        assert getattr(seen["init_args"], "no_index", False) is True
        assert seen["index_calls"] == 1

    # ── Fix 8 (P2): decide/list-kinds/list-sources route the shared target ──

    def test_list_kinds_routes_embedded_path(self, tmp_path, monkeypatch):
        """#715 P2 conf 75: list-kinds must NOT hardcode docker://localhost —
        a TORTOISE_DB_PATH target resolves to the embedded path."""
        from tortoise import __main__ as m
        from tortoise.sdk import TortoiseSDK
        db_path = str(tmp_path / "kinds.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        _delenv_falkordb(monkeypatch)

        # #11609: `list_kinds` answers through the orientation container.
        with mock.patch.object(TortoiseSDK, "__init__", return_value=None), \
             mock.patch.object(TortoiseSDK, "graph_overview", return_value=[]), \
             mock.patch("tortoise.projection.FalkorProjection") as FP:
            rc = m._cmd_list_kinds(mock.Mock(cmd="list-kinds"))

        assert rc == 0
        assert FP.from_uri.called is False  # never the localhost hardcode
        assert FP.call_args.kwargs.get("path") == db_path

    def test_list_sources_routes_embedded_path(self, tmp_path, monkeypatch):
        """#715 P2 conf 75: list-sources routes the shared target too."""
        from tortoise import __main__ as m
        from tortoise.sdk import TortoiseSDK
        db_path = str(tmp_path / "sources.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        _delenv_falkordb(monkeypatch)

        # #11609: `list_sources` answers through `list_knowledge(kind='source')`.
        with mock.patch.object(TortoiseSDK, "__init__", return_value=None), \
             mock.patch.object(TortoiseSDK, "_list_knowledge", return_value=[]), \
             mock.patch("tortoise.projection.FalkorProjection") as FP:
            rc = m._cmd_list_sources(mock.Mock(cmd="list-sources"))

        assert rc == 0
        assert FP.from_uri.called is False
        assert FP.call_args.kwargs.get("path") == db_path

    def test_decide_routes_uri_target(self, monkeypatch):
        """#715 P2 conf 75: decide resolves --db or env through the shared
        target resolution — a TORTOISE_DB_URI is routed via from_uri, never
        the hardcoded docker://localhost default."""
        from tortoise import __main__ as m
        uri = "redis://:pw@db.example.com:6379/tortoise"
        monkeypatch.setenv("TORTOISE_DB_URI", uri)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _delenv_falkordb(monkeypatch)

        seen: dict = {}
        with mock.patch.object(m, "_projection_for",
                               side_effect=lambda t: seen.update(
                                   target=t) or mock.Mock()):
            rc = m._cmd_decide(mock.Mock(
                input=None, options='{"opt:a": "Option A"}',
                criteria=None, findings=None, edges=None, db=None))

        assert rc == 0
        assert seen.get("target") == uri

    # ── Fix 9 (P2): guarded inline index target + decide relative --db ──

    def test_index_github_inline_bad_falkordb_port_clean_error(self, tmp_path, monkeypatch, capsys):
        """#715 P2 conf 60: the inline `index github` path resolves the DB
        target through the shared guard — a bad FALKORDB_PORT with no --db
        surfaces as a clean CLI error, never a ValueError traceback."""
        import sys as _sys  # noqa: I001
        from tortoise import __main__ as m

        # The extraction pipeline does not exist in the real env — stub the
        # module so the command can reach the DB-target guard.
        fake_pipeline = mock.Mock()
        fake_pipeline.ExtractionPipeline = mock.Mock()
        monkeypatch.setitem(
            _sys.modules, "tortoise.extraction_pipeline", fake_pipeline)

        (tmp_path / "README.md").write_text("# Hi\n")
        monkeypatch.setenv("FALKORDB_HOST", "localhost")
        monkeypatch.setenv("FALKORDB_PORT", "not-an-int")
        monkeypatch.delenv("FALKORDB_PASSWORD", raising=False)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)

        rc = m._cmd_index_github(mock.Mock(
            url=str(tmp_path), branch="main", background=False, db=None))

        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert rc == 1
        assert "Invalid DB target" in out
        assert "FALKORDB_PORT" in out
        assert "Traceback" not in out

    def test_decide_relative_db_clean_error(self, monkeypatch, capsys):
        """#715 P2 conf 55: `decide --db <relative>` is rejected by
        _projection_for's RELATIVE_PATH_ERROR — now INSIDE the guarded try,
        so it surfaces as a clean CLI error, never a traceback."""
        from tortoise import __main__ as m
        from tortoise.sdk import TortoiseSDK

        with mock.patch.object(TortoiseSDK, "__init__", return_value=None):
            rc = m._cmd_decide(mock.Mock(
                input=None, options='{"opt:a": "Option A"}',
                criteria=None, findings=None, edges=None,
                db="relative/path.db"))

        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert rc == 1
        assert "Invalid DB target" in out
        assert "relative" in out
        assert "Traceback" not in out

    # ── Fix 10 (P2): no credential at ANY non-doctor catch site ──

    @pytest.mark.parametrize("command", ["init", "list-kinds", "index", "decide"])
    def test_mask_applied_at_non_doctor_catch_sites(self, command, monkeypatch, capsys, tmp_path):
        """#720 P2 conf 55: the userinfo mask must be applied at every
        non-doctor catch site, not just doctor. A bolt:// (unsupported-
        scheme) URI with a credential falls into RELATIVE_PATH_ERROR with
        the RAW URI embedded in the message — whichever command surfaces
        it, the secret must never reach stdout/stderr and the masked URI
        (host/path intact) must appear instead."""
        from tortoise import __main__ as m

        uri = "bolt://user:sup3rsekrit@host:7687/g"
        (tmp_path / "README.md").write_text("# repo\n", encoding="utf-8")

        if command == "init":
            # catch site __main__.py:331 — explicit --path that is not a
            # supported-scheme URI → relative-path reject embeds the raw URI
            rc = m._cmd_init(mock.Mock(path=uri, cmd="init", yes=True,
                                       api_key=None))
        elif command == "list-kinds":
            # catch site __main__.py:1867 — env TORTOISE_DB_URI with an
            # unsupported scheme falls through to the path branch → reject
            monkeypatch.setenv("TORTOISE_DB_URI", uri)
            monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
            _delenv_falkordb(monkeypatch)
            rc = m._cmd_list_kinds(mock.Mock(cmd="list-kinds"))
        elif command == "index":
            # catch site __main__.py:1596 — standalone `index github` with
            # no --db resolves the shared env target → reject
            monkeypatch.setenv("TORTOISE_DB_URI", uri)
            monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
            _delenv_falkordb(monkeypatch)
            rc = m._cmd_index_github(mock.Mock(
                url=str(tmp_path), branch="main", background=False, db=None))
        elif command == "decide":
            # catch site __main__.py:1995 — decide --db with an unsupported-
            # scheme URI → _projection_for's hard-reject embeds the raw URI
            from tortoise.sdk import TortoiseSDK
            with mock.patch.object(TortoiseSDK, "__init__", return_value=None):
                rc = m._cmd_decide(mock.Mock(
                    input=None, options='{"opt:a": "Option A"}',
                    criteria=None, findings=None, edges=None, db=uri))

        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert rc == 1
        assert "Invalid DB" in out  # clean CLI error, actionable prefix
        assert "Traceback" not in out
        assert "sup3rsekrit" not in out  # credential never reaches output
        assert "bolt://:***@host:7687/g" in out  # masked, host/path intact

def test_index_sessions_constructor_failure_clean_error(monkeypatch, capsys, tmp_path):
    """Round-11: TortoiseSDK() constructor raise (FLY_APP_NAME production
    guard with empty URI) must produce a clean CLI error — no raw traceback,
    exit 1 — same contract as unreachable-graph."""
    import os  # noqa: F401, I001
    import sys as _sys
    import tortoise.__main__ as m
    monkeypatch.setenv("FLY_APP_NAME", "dummy")
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setattr(_sys, "argv", ["tortoise", "index", "sessions"])
    rc = m.main()
    err = capsys.readouterr().err
    assert rc == 1
    assert "graph unreachable" in err
    assert "Traceback" not in err


class TestOnboardCountExcludesNonContentDirs:
    """#2201: the 'Found N markdown files' ANNOUNCE sites (init auto-index and
    the indexer itself — the onboard step-3 index runs the REAL indexer, its
    duplicate count line was removed) share the indexer's discovery — .venv
    and other non-content dirs must not inflate the announced count (the
    652-announced vs 527-walked divergence from the issue repro)."""

    @staticmethod
    def _repo_with_junk(tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "README.md").write_text("# readme\n\ncontent\n")
        junk = repo / ".venv"
        junk.mkdir()
        (junk / "junk.md").write_text("# junk\n\nbody\n")
        return repo

    @staticmethod
    def _embedded_env(monkeypatch, tmp_path):
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "onboard.db"))
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        _delenv_falkordb(monkeypatch)

    def test_onboard_announce_count_excludes_venv(self, tmp_path, monkeypatch, capsys):
        """`tortoise onboard` step 3 runs the REAL indexer, which announces
        only the README (1 md file — the .venv/junk.md must not inflate the
        count). The README has no ## headers, so nothing is indexed; the
        all-empty run still exits 0 and onboard completes."""
        from tortoise import __main__ as m
        repo = self._repo_with_junk(tmp_path)
        self._embedded_env(monkeypatch, tmp_path)

        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor", return_value=0), \
             mock.patch("subprocess.run") as fake_run:
            fake_run.return_value.returncode = 0  # git repo detected
            fake_run.return_value.stdout = str(repo)
            # #715 P2 (prescription): dispatch through the REAL argparse
            # parser, not a hand-built Namespace/bare Mock — those drift.
            rc = m.main(["onboard"])

        out = capsys.readouterr().out
        assert rc == 0, out
        # Exactly ONE announce: the real indexer's bare line. The two-space
        # pre-announce was removed from _cmd_onboard — a revert would print
        # "  Found N markdown files. Indexing…" again (count N, whether the
        # shared count of 1 or a raw-rglob count of 2) and fail the regex.
        assert out.count("Found 1 markdown files. Indexing…") == 1, out
        assert not re.search(
            r"^  Found \d+ markdown files\. Indexing…", out, re.M), out
        assert "junk.md" not in out, "non-content files must not be announced"
        assert "Onboarding complete." in out, out

    def test_onboard_mixed_unreadable_and_noclaims_never_completes(
            self, tmp_path, monkeypatch, capsys):
        """Post-#2215 regression at the onboard gate: a FRESH repo whose
        index run indexes 0 while mixing an unreadable file (dangling
        symlink) with a no-claims stub exits 1 from the indexer — the
        pre-fix rc rule masked it as skipped>0 prior success, so onboard
        printed "Onboarding complete." over an empty graph. Now it must
        print "❌ Index failed" and never complete."""
        from tortoise import __main__ as m
        repo = tmp_path / "repo-mixed"
        repo.mkdir()
        # No-claims stub (no ## sections → skipped, never hash-marked).
        (repo / "README.md").write_text(
            "# Test Repo\n\nNo extractable sections here.\n")
        # Dangling symlink — the #2201 unreadable class.
        (repo / "data").mkdir()
        missing = repo / "data" / "ONTOLOGY_v2.5.md"
        (repo / "data" / "ONTOLOGY.md").symlink_to(missing)
        self._embedded_env(monkeypatch, tmp_path)

        with mock.patch.object(m, "_cmd_init", return_value=0), \
             mock.patch.object(m, "_cmd_demo", return_value=0), \
             mock.patch.object(m, "_cmd_doctor", return_value=0), \
             mock.patch("subprocess.run") as fake_run:
            fake_run.return_value.returncode = 0  # git repo detected
            fake_run.return_value.stdout = str(repo)
            rc = m.main(["onboard"])

        out = capsys.readouterr().out
        assert rc == 1, f"mixed-failure onboard must exit 1, got rc={rc}: {out}"
        assert "Index failed" in out, out
        assert "Onboarding complete." not in out, (
            "onboard must never announce completion over an unindexed graph")
        assert "Done: 0 indexed, 1 skipped, 1 unreadable, 0 errors" in out, out

    def test_init_autoindex_announce_count_excludes_venv(self, tmp_path,
                                                        monkeypatch, capsys):
        """`tortoise init --yes` auto-index announce counts the README only —
        same shared discovery as the indexer (#2201)."""
        from tortoise import __main__ as m
        repo = self._repo_with_junk(tmp_path)
        self._embedded_env(monkeypatch, tmp_path)

        with mock.patch("subprocess.run") as fake_run, \
             mock.patch("subprocess.Popen") as fake_popen, \
             mock.patch("tortoise.projection.FalkorProjection"), \
             mock.patch("tortoise.sdk.TortoiseSDK") as fake_sdk:
            fake_run.return_value.returncode = 0  # git repo detected
            fake_run.return_value.stdout = str(repo)
            # #11609: `TortoiseSDK.status` retired into
            # `graph_overview(section="status")`, which is the call `_cmd_init`
            # actually makes — the old `status` stub configured a name the code
            # no longer reads.
            fake_sdk.return_value.graph_overview.return_value = {"counts": {"Point": 1}}
            # #715 P2 (prescription): dispatch through the REAL argparse
            # parser, not a hand-built Namespace/bare Mock — those drift.
            rc = m.main(["init", "--yes"])

        out = capsys.readouterr().out
        assert rc == 0, out
        assert "Found 1 markdown files in this repo. Auto-indexing…" in out, out
        assert "junk.md" not in out, "non-content files must not be announced"
        assert fake_popen.called

