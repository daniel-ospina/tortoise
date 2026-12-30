"""#2121 — the Hermes two-way seam (epic #2080 end-state platform).

Hermes (NousResearch/hermes-agent) is the ONE harness in the seam family whose
per-turn surface is a NATIVE PLUGIN rather than a shell command: the injection
contract is ``register(ctx)`` → ``ctx.register_hook("pre_llm_call", cb)`` and
the callback's RETURN value (``{"context": ...}``) is appended to the current
turn's user message (docs ``plugins/index.md`` §"``pre_llm_call`` context
injection"; ``agent/turn_context.py::_collect_pre_llm_call_context``). There is
therefore no registration file whose "command" can point at
``volunteer-turn.sh``, and this seam ships a directory plugin instead.

This file pins both directions of the seam, at the surfaces a regression would
actually move:

1. ``tortoise install hermes`` — the agent-first onboarding writes the shipped
   plugin (``plugin.yaml`` + ``__init__.py``) under
   ``<dir>/.hermes/plugins/tortoise-volunteer/``; it is idempotent, refuses a
   foreign directory of the same name, and ``--uninstall`` deletes only what it
   can prove it wrote.
2. The INSTALLED plugin, executed for real (imported from the installed path
   with a fake ``tortoise`` reflex on PATH): ``register()`` wires
   ``pre_llm_call``, the handler runs the shared reflex, returns
   ``{"context": block}``, passes the harness ``session_id`` through (the
   reflex's cross-turn re-mention suppression), bounds the block below
   Hermes' 10,000-char spill cap, and fails OPEN (no injection) on a missing
   reflex / the kill switch.
3. ``parse_hermes`` — the ingest half, over a REAL SQLite ``state.db`` fixture
   shaped from the store's own DDL (``hermes_state_common.py``): the live
   transcript is ``messages.active = 1`` ordered by ``id`` (``timestamp`` is
   NOT monotonic), generated compaction summaries and non-user/assistant roles
   are skipped, the default selection is the most recently started session,
   and the store is opened read-only (a backfill must never mutate a live
   Hermes store).
"""

from __future__ import annotations

import importlib.util
import io
import json
import logging
import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError

import pytest

from tortoise.session_import import (
    PARSERS,
    parse_hermes,
    parse_transcript,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PY = sys.executable
_PLUGIN_MARKER = "tortoise-hermes-plugin"

# Hermes' reserved content-encoding sentinel, written literally and independently
# of the implementation: `hermes_state_messages.py::_CONTENT_JSON_PREFIX`. A list
# or dict ``content`` is stored as this prefix + ``json.dumps(...)`` (sqlite3
# binds only scalars) and decoded back by ``_decode_content``.
_HERMES_JSON_PREFIX = "\x00json:"

# The subset of the Hermes store DDL this seam reads, kept faithful to
# ``hermes_state_common.py`` (column names/types + the ``active`` /
# ``_compressed_summary`` defaults the parser filters on).
_STATE_DB_DDL = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    started_at REAL NOT NULL,
    message_count INTEGER DEFAULT 0
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    tool_calls TEXT,
    tool_name TEXT,
    timestamp REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    compacted INTEGER NOT NULL DEFAULT 0,
    _compressed_summary INTEGER NOT NULL DEFAULT 0
);
"""


def _env(**extra) -> dict:
    env = {**os.environ, "TORTOISE_SECRET_PEPPER": "test-static-pepper"}
    env.update(extra)
    return env


@pytest.fixture(autouse=True)
def _isolated_hermes_home(tmp_path, monkeypatch):
    """Isolate both Tortoise and Hermes state for every test in this module.

    #15545 made `tortoise install hermes` write the GLOBAL plugin directory
    (``$HERMES_HOME/plugins/``) and merge the MCP entry into
    ``$HERMES_HOME/config.yaml`` — both resolved from this variable. Without
    this fixture every install test in the file would write into the running
    developer's own ``~/.hermes`` (measured: it did, before the fixture).
    """
    # Even with --dir, the installer uses ~/.tortoise for credentials and settings.
    user_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("USERPROFILE", str(user_home))
    assert Path.home().is_relative_to(tmp_path), "Refusing to install outside the test home"
    home = tmp_path / "hermes-home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _hermes_home() -> Path:
    return Path(os.environ["HERMES_HOME"])


def _run(argv, env, cwd: str | None = None):
    return subprocess.run(
        [_PY, "-m", "tortoise", *argv],
        env=env, cwd=cwd, capture_output=True, text=True, timeout=180,
    )


def _make_state_db(path: Path, sessions: dict[str, list[dict]],
                   started: dict[str, float] | None = None) -> Path:
    """Write a real Hermes-shaped ``state.db``.

    ``sessions``: {session_id: [message dicts]}; each message carries ``id``
    (insertion order), ``role``, ``content`` and optional ``active`` /
    ``summary`` flags.

    The store is written in WAL mode — Hermes' own mode — and closed, which
    checkpoints and reaps ``-wal``/``-shm``. That leaves a WAL store whose
    ``-shm`` is ABSENT: exactly the shape where an IN-PLACE read-only open
    makes SQLite CREATE the sidecars beside it (the source directory is
    written), which the snapshot reader must avoid.
    """
    started = started or {}
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_STATE_DB_DDL)
        for sid, msgs in sessions.items():
            conn.execute("INSERT INTO sessions (id, started_at) VALUES (?, ?)",
                         (sid, started.get(sid, 1_000.0)))
            for m in msgs:
                conn.execute(
                    "INSERT INTO messages (id, session_id, role, content, "
                    "timestamp, active, _compressed_summary) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (m["id"], sid, m["role"], m.get("content"),
                     m.get("ts", float(m["id"])),
                     1 if m.get("active", True) else 0,
                     1 if m.get("summary", False) else 0))
        conn.commit()
    finally:
        conn.close()
    return path


def _make_live_wal_state_db(path: Path, rows: list[tuple[int, str, str]]) -> Path:
    """A Hermes store in WAL mode with `-wal`/`-shm` ON DISK — the LIVE shape.

    SQLite deletes the sidecars when the last connection closes (it checkpoints
    on close), so every file is saved while the connection is open and restored
    afterwards. ⛔ ALL THREE FILES, FROM THE SAME INSTANT — main included. Saving
    only the sidecars let the close checkpoint the rows into the MAIN file first,
    so the restored `-wal` was a stale copy: a reader that ignored it returned
    the turns anyway and "reachable only through the WAL" was false (measured:
    the main file alone answered `SELECT count(*) FROM messages` with 2). With
    the same-instant images written back, the DDL and the rows exist ONLY in the
    `-wal` and a reader that ignores it sees no tables at all. The rows are
    committed with ``wal_autocheckpoint=0``. ``rows`` are ``(id, role, content)``.
    """
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_STATE_DB_DDL)
        conn.execute("INSERT INTO sessions (id, started_at) VALUES ('s1', 1000.0)")
        # Autocheckpoint OFF *before* the inserts, so every row's pages stay in
        # the WAL and the main db file is never rewritten by the close.
        conn.execute("PRAGMA wal_autocheckpoint=0")
        for row_id, role, content in rows:
            conn.execute(
                "INSERT INTO messages (id, session_id, role, content, "
                "timestamp) VALUES (?, 's1', ?, ?, ?)",
                (row_id, role, content, float(row_id)))
        conn.commit()
        image = {p: p.read_bytes()
                 for p in (path,
                           path.with_name(path.name + "-wal"),
                           path.with_name(path.name + "-shm")) if p.exists()}
    finally:
        conn.close()
    assert any(str(p).endswith(("-wal", "-shm")) for p in image), (
        "the WAL fixture produced no sidecars to pin")
    for p, data in image.items():
        p.write_bytes(data)
    return path


# ── 1. `tortoise install hermes` — the shipped plugin registration ───────


def _plugin_dir(root: Path) -> Path:
    return root / ".hermes" / "plugins" / "tortoise-volunteer"


def test_install_hermes_writes_shipped_plugin(tmp_path):
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    target = _plugin_dir(tmp_path)
    manifest = (target / "plugin.yaml").read_text()
    init = (target / "__init__.py").read_text()
    # The injection contract Hermes' own doctor validates: the declared hook
    # must be the hook `register(ctx)` actually registers.
    assert "pre_llm_call" in manifest
    assert 'ctx.register_hook("pre_llm_call", on_pre_llm_call)' in init
    # Ownership marker — the thing --uninstall and the overwrite refusal key on.
    assert _PLUGIN_MARKER in init
    assert _PLUGIN_MARKER in manifest
    assert "Installed" in r.stdout


def test_install_hermes_is_idempotent_and_uninstalls(tmp_path):
    _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    target = _plugin_dir(tmp_path)
    marker_text = (target / "__init__.py").read_text()
    # A reinstall UPDATES in place (never a second copy, never a refusal).
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    assert "Updated" in r.stdout
    assert (target / "__init__.py").read_text() == marker_text
    # --uninstall removes the plugin, leaving the .hermes tree clean.
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall"],
             _env())
    assert r.returncode == 0, r.stderr
    assert not target.exists()
    # Uninstalling again is a clean no-op, never an inverted reinstall.
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall"],
             _env())
    assert r.returncode == 0, r.stderr
    assert not target.exists()


def test_install_hermes_writes_atomically(tmp_path):
    """The plugin files go through `_atomic_write_text` (#3918): a reinstall
    REPLACES the directory entry (fresh temp + ``os.replace``) instead of
    truncating in place, and a planted leaf symlink pointing outside the
    install dir is replaced rather than written THROUGH (#2121 review)."""
    _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    target = _plugin_dir(tmp_path)
    before = os.stat(target / "plugin.yaml").st_ino
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    # write_text keeps the inode (truncate-in-place); os.replace swaps it.
    assert os.stat(target / "plugin.yaml").st_ino != before

    # The root→target symlink guard never inspects the LEAF files, so only
    # the atomic replace stops a planted `plugin.yaml` symlink from writing
    # through to a file outside the install dir.
    outside = tmp_path / "outside.yaml"
    outside.write_text("ORIGINAL\n")
    (target / "plugin.yaml").unlink()
    (target / "plugin.yaml").symlink_to(outside)
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    assert outside.read_text() == "ORIGINAL\n"
    assert not (target / "plugin.yaml").is_symlink()
    assert (target / "plugin.yaml").is_file()


def test_install_hermes_prints_the_required_activation_steps(tmp_path):
    """Hermes gates a project plugin through TWO opt-ins this installer cannot
    perform: ``HERMES_ENABLE_PROJECT_PLUGINS`` (off by default) and
    ``plugins.enabled`` (``hermes plugins enable``). Printing plain success
    over a plugin Hermes never loads is an inert install read as a working
    seam (#3808 R13), so BOTH required steps plus the real ingestion command
    must be in the output (#2121 review P1).
    """
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "HERMES_ENABLE_PROJECT_PLUGINS=1" in out
    assert "hermes plugins enable tortoise-volunteer" in out
    # The documented ingestion command must actually run — `--file` is
    # required, so the old `sessions import --harness hermes <state.db>` form
    # failed with an argparse error.
    assert ("tortoise sessions import --harness hermes --file <state.db>"
            in out)


def test_install_hermes_dry_run_writes_nothing(tmp_path):
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--dry-run"],
             _env())
    assert r.returncode == 0, r.stderr
    assert "[dry-run]" in r.stdout
    assert not _plugin_dir(tmp_path).exists()


def test_install_hermes_refuses_foreign_plugin_dir(tmp_path):
    """A `tortoise-volunteer` directory this installer did not write is never
    overwritten — and never deleted by --uninstall."""
    target = _plugin_dir(tmp_path)
    target.mkdir(parents=True)
    (target / "__init__.py").write_text("def register(ctx):\n    pass\n")
    user_bytes = (target / "__init__.py").read_text()
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 1
    assert "refusing to overwrite" in r.stderr.lower()
    assert (target / "__init__.py").read_text() == user_bytes
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall"],
             _env())
    assert r.returncode == 1
    assert "refusing to delete" in r.stderr.lower()
    assert (target / "__init__.py").read_text() == user_bytes


def test_install_hermes_refuses_file_where_plugin_dir_belongs(tmp_path):
    target = _plugin_dir(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text("not a directory")
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 1
    assert "not a directory" in r.stderr
    assert target.read_text() == "not a directory"


def test_install_hermes_replaces_a_dangling_plugin_symlink(tmp_path):
    """A DANGLING in-root symlink at the plugin path is neither a directory
    nor a file: ``exists()`` follows the link and is False, so the ownership
    guards skip it and ``mkdir(exist_ok=True)`` re-raises FileExistsError —
    rc 1 with an opaque traceback — while the write-free dry run reports
    success over the SAME tree (#2121 review). The file seams REPLACE a
    dangling leaf symlink, so a directory-shaped seam does too: the link is
    dropped, the real directory created, and the install succeeds.

    MUTATION: drop the ``unlink()`` → the real install exits 1 (RED).
    """
    target = _plugin_dir(tmp_path)
    target.parent.mkdir(parents=True)
    target.symlink_to("./missing-dir")  # dangling, resolves INSIDE root
    assert target.is_symlink() and not target.exists()

    # The dry run must not report a success the real run cannot deliver.
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--dry-run"],
             _env())
    assert r.returncode == 0, r.stderr

    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    assert not target.is_symlink()
    assert (target / "plugin.yaml").is_file()
    assert (target / "__init__.py").is_file()


def test_install_hermes_uninstall_keeps_unrelated_files(tmp_path):
    """Only the two files the installer wrote are removed; a file the USER
    added keeps the directory alive (an uninstall never deletes what it
    cannot prove it created)."""
    _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    target = _plugin_dir(tmp_path)
    (target / "notes.txt").write_text("user data\n")
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall"],
             _env())
    assert r.returncode == 0, r.stderr
    assert target.is_dir()
    assert (target / "notes.txt").read_text() == "user data\n"
    assert not (target / "__init__.py").exists()


# ── 1b. The MCP entry — the half that makes `tortoise_*` exist (#15545) ──


def _config_text() -> str:
    return (_hermes_home() / "config.yaml").read_text()


def test_install_hermes_merges_the_mcp_entry_and_keeps_the_users_config(
        tmp_path):
    """`tortoise install hermes` must give Hermes the TOOLS, not only the
    recall hook: without an `mcp_servers.tortoise` entry the `tortoise_*` tools
    do not exist for a Hermes user at all (#15545's stage 1).

    The merge is a LINE edit over the user's own text, so every comment, every
    other server and the key order survive — a `yaml.dump` round-trip would
    silently rewrite a file the user maintains by hand.

    MUTATION: drop the `install_mcp_entry` call from the hermes branch — the
    entry never appears and this test reds.
    """
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "# my own hermes config — keep my comments\n"
        "model:\n"
        "  name: hermes-3\n"
        "mcp_servers:\n"
        "  filesystem:\n"
        "    command: \"npx\"\n"
        "    args: [\"-y\", \"@modelcontextprotocol/server-filesystem\", \"/tmp\"]\n"
        "web:\n"
        "  backend: firecrawl\n")

    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    text = _config_text()
    # The user's own lines are intact, in order, comments included.
    assert "# my own hermes config — keep my comments" in text
    assert text.index("model:") < text.index("mcp_servers:") < text.index("web:")
    assert "@modelcontextprotocol/server-filesystem" in text
    assert "backend: firecrawl" in text
    # And ours is there, in the documented OAuth shape (no credential).
    assert "tortoise:" in text
    assert '"https://api.premiselabs.co/mcp"' in text
    assert "auth: oauth" in text
    assert "Bearer" not in text
    # The install says what it wrote.
    assert "mcp_servers.tortoise" in r.stdout
    # It parses — a merge that produced invalid YAML would be worse than none.
    import yaml
    parsed = yaml.safe_load(text)
    assert parsed["mcp_servers"]["tortoise"]["url"] == \
        "https://api.premiselabs.co/mcp"
    assert parsed["mcp_servers"]["filesystem"]["command"] == "npx"


def test_install_hermes_is_idempotent_on_the_mcp_entry(tmp_path):
    """A second run writes nothing and does not restate the entry as new."""
    _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    before = _config_text()
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    assert _config_text() == before
    assert "already points mcp_servers.tortoise at Tortoise" in r.stdout


def test_install_hermes_refuses_to_touch_a_foreign_mcp_entry(tmp_path):
    """An `mcp_servers.tortoise` this installer cannot prove it wrote is never
    overwritten, and the refusal says WHAT it found — the same ownership rule
    the hook registrations already follow (`_invokes_script`)."""
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    foreign = ("mcp_servers:\n"
               "  tortoise:\n"
               "    command: npx\n"
               "    args: [\"someone-elses-bridge\"]\n")
    config.write_text(foreign)
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 1
    assert "cannot prove it wrote" in r.stderr
    # It says what it found, not just that it refused.
    assert "command 'npx'" in r.stderr
    assert config.read_text() == foreign
    # …and --uninstall refuses the same entry rather than deleting it.
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall"],
             _env())
    assert r.returncode == 1
    assert "not provably ours" in r.stderr
    assert config.read_text() == foreign


def test_install_hermes_installs_both_plugin_targets(tmp_path):
    """Hermes reads `$HERMES_HOME/plugins/` (global) unconditionally and a
    project-local `.hermes/plugins/` only with
    `HERMES_ENABLE_PROJECT_PLUGINS=1`. Writing only the project copy is what
    left the seam inert for a plain `tortoise install hermes`."""
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    global_dir = _hermes_home() / "plugins" / "tortoise-volunteer"
    assert (global_dir / "plugin.yaml").is_file()
    assert (global_dir / "__init__.py").is_file()
    assert _PLUGIN_MARKER in (global_dir / "__init__.py").read_text()
    assert (global_dir / "__init__.py").read_text() == \
        (_plugin_dir(tmp_path) / "__init__.py").read_text()
    assert "(global)" in r.stdout and "(project)" in r.stdout


def test_install_hermes_bearer_form_keeps_the_token_out_of_the_config(tmp_path):
    """A `tt_` key given to the installer goes to Hermes' own `.env` and the
    config carries only the documented `${VAR}` reference — a literal token in
    `config.yaml` is the leak the env-indirection exists to prevent.

    A value that is not a Tortoise key is REFUSED, never written.
    """
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--api-key",
              "sk-not-a-tortoise-key"], _env())
    assert r.returncode == 1
    assert "not a Tortoise key" in r.stderr
    assert not (_hermes_home() / ".env").exists()
    # The refusal lands before the config merge, so nothing was written there
    # either.
    assert not (_hermes_home() / "config.yaml").exists()

    r = _run(["install", "hermes", "--dir", str(tmp_path), "--api-key",
              "tt_live_key_123"], _env())
    assert r.returncode == 0, r.stderr
    text = _config_text()
    assert "Bearer ${MCP_TORTOISE_API_KEY}" in text
    assert "tt_live_key_123" not in text
    assert "tt_live_key_123" in (_hermes_home() / ".env").read_text()
    # `auth: oauth` and a static header are alternatives, never both.
    assert "auth: oauth" not in text


def test_a_scoped_tk_key_is_accepted_like_the_mcp_boundary_accepts_it(tmp_path):
    """`tk_` is a Tortoise key too — the product's graph mint EMITS it as one.

    The refusal used to be `tt_`-only, so a key copied from the dashboard's
    per-graph mint (``tortoise/hosted_api.py``: ``prefix = "tk_" if
    (final_scopes or graph_id) else "tt_"``, which is the body
    ``mintGraphKey`` posts) aborted the install BEFORE the MCP entry was
    written: the user kept a plugin and got no ``tortoise_*`` tools at all.
    The accepted set is the boundary's own (`tortoise/mcp_auth.py`:
    ``Bearer tt_<key>/tk_<key>``), pinned here so it cannot drift back.
    """
    from tortoise import auth as _auth
    from tortoise import hermes_config

    assert hermes_config._API_KEY_PREFIXES == _auth.API_KEY_PREFIXES, (
        "the installer's accepted key families must be the mint's")

    r = _run(["install", "hermes", "--dir", str(tmp_path), "--api-key",
              "tk_scoped_key_123"], _env())
    assert r.returncode == 0, r.stderr
    assert "not a Tortoise key" not in r.stderr
    text = _config_text()
    # The tool surface actually landed: the bearer form references the variable.
    assert "Bearer ${MCP_TORTOISE_API_KEY}" in text
    assert "tk_scoped_key_123" in (_hermes_home() / ".env").read_text()
    assert "tk_scoped_key_123" not in text


def test_a_failed_mode_repair_is_a_refusal_not_a_silent_success(tmp_path,
                                                               monkeypatch):
    """A `chmod` that fails must not read as "already tight".

    The idempotent re-run is the path that repairs a pre-0600 `.env`; when the
    chmod is refused (a read-only mount, a file owned by another user) the live
    key stays group/world readable. `_tighten_secret_mode` answered `None` for
    BOTH "nothing to do" and "could not do it", so the run printed success
    over a credential anybody on the host can read.
    """
    from tortoise import hermes_config

    env_file = _hermes_home() / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(f"{hermes_config.BEARER_ENV_VAR}=tt_live_key_123\n")
    env_file.chmod(0o644)

    real_chmod = os.chmod

    def refuse_the_repair(path, mode, *args, **kwargs):
        if Path(path) == env_file:
            raise PermissionError(13, "Operation not permitted")
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", refuse_the_repair)
    result = hermes_config.install_mcp_entry(api_key="tt_live_key_123")

    assert not result.ok, "a credential left world-readable reported success"
    assert "still at 644" in (result.refusal or ""), result.refusal
    assert "could not tighten it to 600" in (result.refusal or ""), result.refusal
    assert env_file.stat().st_mode & 0o777 == 0o644


def test_the_bearer_credential_file_is_private(tmp_path):
    """The `.env` carries a live `tt_` token, so it must not be world-readable.

    The module's whole purpose is "the token stays out of `config.yaml`" — and it
    stayed out and landed `0644` in the sibling file instead, in a `0755`
    `~/.hermes`, because `_write` defaulted a NEW file to `0o644`. The repo pins
    key-carrying configs at `0o600` (the credential writer, the capture-install
    backups); this is the same class.
    """
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--api-key",
              "tt_live_key_123"], _env())
    assert r.returncode == 0, r.stderr
    env_file = _hermes_home() / ".env"
    assert "tt_live_key_123" in env_file.read_text()
    assert env_file.stat().st_mode & 0o077 == 0, (
        f"{env_file} is {env_file.stat().st_mode & 0o777:o} — a credential file "
        "must not be group/world accessible")


def test_uninstall_keeps_the_credential_when_the_entry_cannot_be_removed(
        tmp_path):
    """An uninstall over a form it cannot invert must not delete the credential.

    ⛔ THE NAME USED TO SAY "when there is no entry to remove", which this test
    has not exercised since the flow-style arm became a refusal: this config DOES
    carry a `tortoise` entry, in the flow style the module refuses to rewrite. The
    absent-entry case is its own test below, and it is the one that returns 0.

    Deleting `MCP_TORTOISE_API_KEY` on a refusal leaves a `Bearer
    ${MCP_TORTOISE_API_KEY}` reference dangling in a config the run did not
    touch, and reports it as a removal — an uninstall that breaks a working file
    and claims it changed nothing.
    """
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    # The flow style our merge REFUSES to invert, carrying our header.
    body = ("mcp_servers: {tortoise: {url: 'https://api.premiselabs.co/mcp', "
            "headers: {Authorization: 'Bearer ${MCP_TORTOISE_API_KEY}'}}}\n")
    config.write_text(body)
    (_hermes_home() / ".env").write_text("MCP_TORTOISE_API_KEY=tt_live_key_123\n")
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall"],
             _env())
    # ⛔ rc=1: an entry this verb DECLINED to remove is a FAILED uninstall. The
    # sentence was honest here and the status was not — a script reading only the
    # exit code believed Tortoise was disconnected while the tools were intact.
    # The merge arm already refuses on this condition, so the two arms agree.
    assert r.returncode == 1, r.stdout + r.stderr
    # ⛔ THE SENTENCE MUST BE THE CONFIG'S, not the plugin's: `"nothing to
    # remove"` also matches the per-target line `… nothing to remove there`, so
    # the weaker assertion passed while the real run printed NOTHING about the
    # config at all (the flow-style arm used to be silent at rc 0).
    assert "cannot invert" in r.stderr, r.stdout + r.stderr
    # ⛔ SCOPED TO THE ENTRY, because this run DID remove things: the CLI deletes
    # the plugin copies before it reaches the config, so "nothing was removed" was
    # false in the very run that printed it.
    assert "the entry was not removed" in r.stderr, r.stdout + r.stderr
    assert "nothing was removed" not in r.stderr, r.stdout + r.stderr
    assert (_hermes_home() / ".env").read_text() == (
        "MCP_TORTOISE_API_KEY=tt_live_key_123\n"), (
        "the credential was deleted from a run that removed no entry — the "
        "config still references it")
    # ⛔ AND THE CONFIG IS BYTE-IDENTICAL, which nothing else here asserts: a
    # regression that wrote a partially-stripped config on this arm would leave
    # every assertion above green. "Refuse" means "touch nothing" only if it is
    # measured.
    assert config.read_text() == body, (
        "a refusal edited the config it declined to invert")


def test_uninstall_is_a_clean_no_op_over_a_config_with_no_entry_of_ours(
        tmp_path):
    """The OTHER side of the same rule: our entry ABSENT is a clean rc 0.

    ⛔ A refusal is for an entry this verb DECLINED to remove, not for a config
    that holds none of ours: gating the cannot-invert refusal on "the
    `mcp_servers` key is present" made an uninstall over a quoted key carrying
    only FOREIGN servers exit 1 and advise removing an entry that does not exist.
    Nothing is ours here, so the run removes the plugin, keeps the credential (the
    config may still reference it) and exits 0.
    """
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    # A REAL install first (plugin + entry), so the uninstall below gets past the
    # CLI's "nothing registered at all" short-circuit and actually reaches the
    # CONFIG arm this test is about.
    installed = _run(["record", "on", "--harness", "hermes"], _env(),
                     cwd=str(tmp_path))
    assert installed.returncode == 0, installed.stderr
    body = ('"mcp_servers":\n  filesystem:\n    command: npx\n')
    config.write_text(body)  # our entry removed BY HAND; a foreign key remains
    (_hermes_home() / ".env").write_text("MCP_TORTOISE_API_KEY=tt_live_key_123\n")
    r = _run(["install", "hermes", "--uninstall"], _env(), cwd=str(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no mcp_servers.tortoise entry" in r.stdout, r.stdout + r.stderr
    # ⛔ THE DISTINGUISHING TEXT, NOT "cannot invert": the arm this pins (a
    # refusal gated on "the mcp_servers key is present") words itself "is not
    # written in a form this verb CAN invert", so a negative assertion on
    # "cannot invert" stayed true while that arm refired.
    assert "not matched at column 0" not in r.stderr, r.stdout + r.stderr
    assert "is not written in a form" not in r.stderr, r.stdout + r.stderr
    assert config.read_text() == body, "a foreign-only config must not be edited"
    assert (_hermes_home() / ".env").read_text() == (
        "MCP_TORTOISE_API_KEY=tt_live_key_123\n"), (
        "the credential was deleted from a run that removed no entry")


def test_a_secret_is_never_left_wider_than_0600(tmp_path):
    """An EXISTING `.env` at 0644 must be REPAIRED when a key is written into it.

    The 0600 default only covered files this installer CREATES; a `.env` a user
    (or an earlier release of this installer) left at 0644 kept that mode while a
    live `tt_` key was written into it. Tightening only — a deliberate 0400 stays.
    """
    env_file = _hermes_home() / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("OPENAI_API_KEY=sk-unrelated\n")
    env_file.chmod(0o644)
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--api-key",
              "tt_live_key_123"], _env())
    assert r.returncode == 0, r.stderr
    assert "tt_live_key_123" in env_file.read_text()
    assert "OPENAI_API_KEY=sk-unrelated" in env_file.read_text(), (
        "the unrelated credential in the same file must survive")
    assert env_file.stat().st_mode & 0o077 == 0, (
        f"a live key was written into a world-readable file "
        f"({env_file.stat().st_mode & 0o777:o})")


def test_a_symlinked_config_is_written_through_not_replaced(tmp_path):
    """A dotfiles-managed `config.yaml` must stay a symlink.

    `os.replace` onto a symlinked path detaches the link and leaves the real
    source stale, so the user's next edit of their dotfiles source stops
    reaching Hermes.
    """
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    source = dotfiles / "config.yaml"
    source.write_text("model: hermes-3\n")
    _hermes_home().mkdir(parents=True, exist_ok=True)
    link = _hermes_home() / "config.yaml"
    link.symlink_to(source)

    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    assert link.is_symlink(), "the user's dotfiles link was replaced by a file"
    assert "tortoise:" in source.read_text(), (
        "the entry landed somewhere other than the file the link names")


def test_a_crlf_config_keeps_its_line_endings(tmp_path):
    """The edit is a LINE edit: the rest of a CRLF file must not be restyled."""
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    original = "model: hermes-4\r\nmcp_servers:\r\n  filesystem:\r\n    command: npx\r\n"
    config.write_bytes(original.encode())
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    text = config.read_bytes().decode()
    assert "tortoise:" in text
    others = [ln for ln in text.splitlines(keepends=True)
              if "tortoise" not in ln and not ln.startswith("    #")]
    assert all(ln.endswith("\r\n") for ln in others), (
        f"the install restyled the user's own lines: {others!r}")


def test_uninstall_dry_run_does_not_report_applied_removals(tmp_path):
    """A dry run speaks in the WOULD tense for BOTH halves, and removes nothing."""
    _run(["install", "hermes", "--dir", str(tmp_path), "--api-key",
          "tt_live_key_123"], _env())
    before_config = _config_text()
    before_env = (_hermes_home() / ".env").read_text()
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall",
              "--dry-run"], _env())
    assert r.returncode == 0, r.stderr
    assert "removed mcp_servers.tortoise" not in r.stdout, r.stdout
    assert "removed MCP_TORTOISE_API_KEY" not in r.stdout, r.stdout
    assert "[dry-run] would remove" in r.stdout
    assert _config_text() == before_config
    assert (_hermes_home() / ".env").read_text() == before_env


def test_install_dry_run_refuses_what_the_real_run_refuses(tmp_path):
    """A prediction that disagrees with the real run is a false PASS."""
    foreign = _hermes_home() / "plugins" / "tortoise-volunteer"
    foreign.mkdir(parents=True, exist_ok=True)
    (foreign / "__init__.py").write_text("not ours\n")
    dry = _run(["install", "hermes", "--dir", str(tmp_path), "--dry-run"], _env())
    real = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert dry.returncode == real.returncode == 1, (dry.returncode, real.returncode)
    assert "refusing to overwrite" in dry.stderr


def test_uninstall_finds_the_entry_when_only_the_entry_is_left(tmp_path):
    """`record off` removes the plugin and KEEPS the entry — that entry is what
    `--uninstall` exists to remove, so it counts as something to remove."""
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    r = _run(["record", "on", "--harness", "hermes"], _env(), cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert _run(["record", "off", "--harness", "hermes"], _env(),
                cwd=str(tmp_path)).returncode == 0
    assert "tortoise:" in config.read_text()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    r = _run(["install", "hermes", "--uninstall"], _env(), cwd=str(elsewhere))
    assert r.returncode == 0, r.stderr
    assert "No hermes registration at" not in r.stdout, r.stdout
    assert "tortoise:" not in config.read_text(), (
        "the entry survived an uninstall that reported success")


def test_uninstall_removes_an_entry_that_is_not_the_first_child(tmp_path):
    """Our entry is not always the FIRST child of `mcp_servers`.

    This installer inserts at the top, but `hermes mcp add` appends and the
    module's own remediation text tells the user to add the entry by hand — and
    the scan broke out at the first SIBLING (`<= child`), so any entry after
    another server was never found and the uninstall exited 0 over it.
    """
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "mcp_servers:\n"
        "  filesystem:\n"
        "    command: npx\n"
        "  tortoise:\n"
        "    url: \"https://api.premiselabs.co/mcp\"\n"
        "    auth: oauth\n")
    r = _run(["install", "hermes", "--uninstall"], _env(), cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    text = config.read_text()
    assert "tortoise:" not in text, (
        "an entry that was not the first child was left in place at rc 0")
    assert "filesystem:" in text and "npx" in text, "the sibling server was lost"


def test_a_comment_between_the_key_and_its_children_stays_with_the_entry():
    """A comment at the KEY's indent that heads the key's CHILDREN is ours.

    Two failure directions, both silent data loss in the user's file:
    swallowing a SIBLING's comment into our block (the `>= indent` arm), and the
    reverse — ending the block at the comment and leaving the children behind,
    re-parented under `mcp_servers` as keys the user never wrote (`changed=True`,
    no refusal, `mcp_servers.url` in the file afterwards).
    """
    from tortoise import hermes_config

    head = ('mcp_servers:\n  tortoise:\n')
    marker = "  # the hosted server\n"
    for children in ('    url: "https://api.premiselabs.co/mcp"\n    auth: oauth\n',
                     '    url: "https://api.premiselabs.co/mcp"\n'):
        text = head + marker + children
        out, result = hermes_config.remove_config_text(text)
        assert result.changed, result.actions
        assert result.refusal is None, result.refusal
        assert "mcp_servers" not in out or out.strip() == "mcp_servers:", out
        assert "url:" not in out and "auth:" not in out, (
            "the entry's children were re-parented into the user's document:\n"
            + out)

    # A comment heading a SIBLING is still NOT ours, in both positions.
    sibling = ('mcp_servers:\n  tortoise:\n    url: "https://api.premiselabs.co/mcp"\n'
               "  # explains the server below, do not delete\n  filesystem:\n"
               "    command: npx\n")
    out, result = hermes_config.remove_config_text(sibling)
    assert result.changed, result.actions
    assert "# explains the server below" in out, out
    assert "filesystem:" in out and "command: npx" in out, out


def test_a_removal_that_would_reparent_children_is_refused_not_written():
    """The semantic verify: everything else under mcp_servers must survive.

    ⛔ THE DOCUMENT IS THE WHOLE POINT. Our entry must be PROVABLY OURS, or the
    ownership arm above refuses first and this test proves nothing about the
    document comparison it is named for (measured: with the semantic guard
    deleted, a `tortoise:` holding `None` stayed green). The entry below is our
    hosted URL, and a comment at column 0 sits BETWEEN its keys — YAML ignores
    comment indentation, so `auth` is still our entry's child while the line
    scan cannot see that and cuts the block at the comment. Removing the
    scanned block would leave `auth: oauth` under `mcp_servers` as a key the
    user never wrote there.
    """
    from tortoise import hermes_config

    text = (f'mcp_servers:\n  tortoise:\n    url: "{hermes_config.MCP_URL}"\n'
            "# notes: the hosted server\n    auth: oauth\n")
    assert hermes_config._entry_is_ours(
        hermes_config._load(text)["mcp_servers"]["tortoise"]), (
        "the fixture must be an entry the ownership arm ACCEPTS, or this test "
        "never reaches the semantic guard")
    out, result = hermes_config.remove_config_text(text)
    assert out == text, "a refusing removal must write nothing"
    assert result.changed is False
    # The DISTINGUISHING sentence, not bare truthiness: the two refusals on this
    # path are opposite diagnoses and only one of them blames the boundary.
    assert "would change other keys under mcp_servers" in (result.refusal or ""), (
        f"refused by the wrong arm: {result.refusal!r}")


def test_a_removal_of_an_entry_that_is_not_ours_is_refused_by_the_ownership_arm():
    """The OTHER arm: `tortoise:` holding nothing provable is never deleted."""
    from tortoise import hermes_config

    text = (f'mcp_servers:\n  tortoise:\n  url: "{hermes_config.MCP_URL}"\n')
    out, result = hermes_config.remove_config_text(text)
    assert out == text, "a refusing removal must write nothing"
    assert result.changed is False
    assert "not provably ours" in (result.refusal or ""), result.refusal


def test_the_mode_repair_sets_the_600_it_promises(tmp_path):
    """`0755` -> `0600`; `~0o077` would have produced a printed lie (`0700`)."""
    from tortoise import hermes_config
    from tortoise.hermes_config import BEARER_ENV_VAR as BEARER

    env_file = _hermes_home() / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(f"{BEARER}=tt_same\n")
    # ⛔ EVERY OLD MODE, INCLUDING THE ONES BELOW 0600 NUMERICALLY. The repair is a
    # bit INTERSECTION, not a numeric `min`: `min(0o444, 0o600)` is `0o444`, so a
    # stale 0444 `.env` kept its group/world READ bits while a live key was written
    # into it. And the printed mode must be the one set — `0444 & 0o600` is 0400.
    for old_mode, expected in ((0o755, 0o600), (0o644, 0o600), (0o660, 0o600),
                               (0o444, 0o400), (0o440, 0o400), (0o404, 0o400)):
        env_file.chmod(old_mode)
        result = hermes_config.install_mcp_entry(api_key="tt_same")
        assert any(f"now {expected:o}" in a for a in result.actions), (
            old_mode, expected, result.actions)
        got = env_file.stat().st_mode & 0o777
        assert got == expected, (oct(old_mode), oct(expected), oct(got))
        assert not got & 0o077, (oct(old_mode), "a key left group/world readable")

    # A dry run predicts the SAME mode the real run sets.
    env_file.chmod(0o444)
    dry = hermes_config.install_mcp_entry(api_key="tt_same", dry_run=True)
    assert any("would tighten" in a and "to 400" in a for a in dry.actions), dry.actions
    assert env_file.stat().st_mode & 0o777 == 0o444, "a dry run changed the mode"

    # And a freshly WRITTEN secret is narrow too, whatever the stale file was.
    # (A DIFFERENT value for the same key is refused — "never rotate a token" — so
    # the stale file here must not already hold our key.)
    env_file.chmod(0o600)
    env_file.write_text("OTHER=1\n")
    env_file.chmod(0o444)
    hermes_config.install_mcp_entry(api_key="tt_rotated")
    assert env_file.stat().st_mode & 0o777 == 0o400, oct(
        env_file.stat().st_mode & 0o777)
    body = env_file.read_text()
    assert "tt_rotated" in body and "OTHER=1" in body, body


def test_an_empty_mode_intersection_uses_the_callers_mode_not_0644(tmp_path):
    """`0o000 & 0o600` is 0 — and `0` used to select the 0o644 fallback.

    ⛔ The old guard was `if mode is not None and file_mode:`, so a stale file at
    `0o000` (or execute-only `0o100`) SKIPPED the intersection and reached
    `os.chmod(tmp, file_mode or 0o644)` — writing a live `tt_` key WORLD-READABLE,
    the one outcome this function promises against ("a secret is never left wider
    than ``mode``"). Such a file is unreadable by its owner, so this arm is
    reachable only when the read succeeded anyway (root, or CAP_DAC_OVERRIDE) —
    which is exactly when the file is somebody's credential.

    `_write` is driven directly, because `install_mcp_entry` must READ the file
    first and cannot get past a 0o000 mode as an ordinary user.
    """
    from tortoise import hermes_config

    target = tmp_path / "env"
    target.write_text("OTHER=1\n")
    target.chmod(0o000)
    hermes_config._write(target, "OTHER=1\nMCP_TORTOISE_API_KEY=tt_live\n",
                         mode=0o600)
    got = target.stat().st_mode & 0o777
    assert got == 0o600, oct(got)
    assert not got & 0o077, f"a secret was left at {got:o} — group/world readable"
    assert "tt_live" in target.read_text()


def test_a_failed_config_write_reports_the_credential_that_did_land(tmp_path):
    """The config write is SECOND, so its failure is a PARTIAL install, not none.

    The secret is deliberately written first (it is what the config's `${VAR}`
    reference reads). So when the config write then fails, the run must say the
    `tt_` credential is on disk — the old sentence claimed nothing had been
    half-written while a live key sat in `~/.hermes/.env`.
    """
    from tortoise import hermes_config
    from tortoise.hermes_config import BEARER_ENV_VAR as BEARER

    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.symlink_to(tmp_path / "definitely-not-checked-out.yaml")
    result = hermes_config.install_mcp_entry(api_key="tt_live_secret")
    assert result.refusal, "a config write failure must refuse"
    assert "PARTIAL" in result.refusal, result.refusal
    assert any(BEARER in a and "did land" in a
               for a in result.actions), result.actions
    assert (config.parent / ".env").exists(), "the credential write is the one that landed"

    # ⛔ THE OTHER ARM: with NO key there is no credential write, and the sentence
    # must not name one — it sent the user to an `~/.hermes/.env` that does not
    # exist. `record on --harness hermes` reaches exactly this path (it calls the
    # merger with no `api_key`).
    secret = config.parent / ".env"
    secret.unlink()
    config.unlink()
    config.symlink_to(tmp_path / "still-not-checked-out.yaml")
    plain = hermes_config.install_mcp_entry()
    assert plain.refusal, plain.refusal
    assert "PARTIAL" not in plain.refusal, plain.refusal
    assert "nothing was written" in plain.refusal, plain.refusal
    assert plain.actions == (), plain.actions
    assert not secret.exists(), "nothing may be written on the no-key path"


def test_a_non_mapping_mcp_servers_is_a_refusal_not_a_traceback(tmp_path):
    """`mcp_servers: 5` / a list / a string parse fine and are not a mapping.

    The removal arm reached for `.get` on the parsed value with only `except
    ValueError` around it, so a reachable CLI path died with `AttributeError`
    AFTER the plugin had been deleted — against this module's contract that every
    shape it cannot reason about becomes a `MergeResult(refusal=…)`.
    """
    from tortoise import hermes_config

    for body in ("mcp_servers: 5\n", "mcp_servers: 'x'\n",
                 "mcp_servers:\n  - tortoise\n"):
        text, result = hermes_config.remove_config_text(body)
        assert text == body, body
        assert result.refusal, (body, result.actions)
        assert "not a mapping" in result.refusal, result.refusal
    # ⛔ THE SENTENCE MUST BE GRAMMATICAL. The template was
    # `a {type} ({value!r})`, so the refusal read "… is not a mapping (a int
    # (5))" — right about the shape, wrong about the English, in the one line a
    # user has to read to understand why their uninstall refused.
    _, int_result = hermes_config.remove_config_text("mcp_servers: 5\n")
    assert "a int" not in int_result.refusal, int_result.refusal
    assert "an int (5)" in int_result.refusal, int_result.refusal
    _, list_result = hermes_config.remove_config_text(
        "mcp_servers:\n  - tortoise\n")
    assert "a list of 1 item" in list_result.refusal, list_result.refusal


def test_an_unparseable_config_is_a_refusal_not_a_no_op():
    """A document PyYAML cannot read is NOT the same answer as "no key".

    ⛔ The parse error was discarded (`servers_seen = None`), which is the same
    value a document with no `mcp_servers` key produces — so a QUOTED key (which
    the line scan cannot see) over a document that does not parse answered "the
    config has no mcp_servers key — nothing to remove" and exited 0, leaving the
    tortoise entry, and therefore the whole tool surface, connected behind a clean
    status. The visible-key path already refused on this condition; now both do.
    """
    from tortoise import hermes_config

    body = '"mcp_servers":\n  tortoise: {url: "https://api.premiselabs.co/mcp"\n'
    text, result = hermes_config.remove_config_text(body)
    assert text == body, "a document that does not parse must not be edited"
    assert result.refusal, result.actions
    assert "could not be read" in result.refusal, result.refusal
    assert "no mcp_servers key" not in (result.refusal or ""), result.refusal
    # ⛔ THE OTHER SHAPE, WHICH IS THE ONE THAT REPRODUCED: the key IS matched at
    # column 0 here, so the refusal has to sit ABOVE the block scan — placed inside
    # `index is None` it covered only the key the line scan cannot see, and this
    # form reached the scan, missed our entry line, and answered "no entry —
    # nothing to remove" at rc 0 over a config holding it.
    visible = 'mcp_servers: {tortoise: {url: "https://x.example/mcp"}\n'
    text, result = hermes_config.remove_config_text(visible)
    assert text == visible, "a document that does not parse must not be edited"
    assert result.refusal, result.actions
    assert "could not be read" in result.refusal, result.refusal


def test_a_yaml_refusal_names_the_problem_on_one_line():
    """The user has to be told what is WRONG, on one line, in both arms.

    ⛔ Two defects, one line of output. PyYAML's dump is multi-line (a caret, a
    `<unicode string>` location, a blank final line), so splicing it in stranded
    the refusal's own closing parenthesis after a caret; and its FIRST line is the
    CONTEXT clause for every `MarkedYAMLError` that carries one (`while scanning
    for the next token`), so a first-line summary named nothing that was wrong.
    The `problem` attribute is the defect itself.
    """
    from tortoise import hermes_config

    # A tab-indented config: the classic YAML mistake, and a ScannerError whose
    # first line is a context clause.
    body = "mcp_servers:\n\ttortoise:\n\t\turl: x\n"
    for label, fn in (("remove", hermes_config.remove_config_text),
                      ("merge", hermes_config.merge_config_text)):
        _, result = fn(body)
        assert result.refusal, (label, result.actions)
        refusal = result.refusal
        assert "\n" not in refusal, (label, refusal)
        assert "it is not valid YAML" in refusal, (label, refusal)
        assert "ScannerError" in refusal, (label, refusal)
        assert "cannot start any token" in refusal, (
            f"{label}: the refusal must name the DEFECT, not the context clause",
            refusal)
        assert "while scanning" not in refusal, (label, refusal)


def test_uninstall_over_an_unparseable_config_is_not_a_clean_no_op(tmp_path):
    """The same document through the CLI: rc 1, not "nothing to remove".

    ⛔ `entry_present()` answered False for a document that does not parse, and
    `--uninstall`'s "is there anything to remove?" short-circuit runs BEFORE
    `remove_mcp_entry` — so this config exited 0 with `No hermes registration …
    nothing to remove` while line 2 of it is a `tortoise` entry, and the refusal
    the module raises for exactly this document was never reached. The tool
    surface stayed connected behind a clean status. The unit test above pins the
    text function; THIS pins the gate that was answering first.
    """
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    body = '"mcp_servers":\n  tortoise: {url: "https://api.premiselabs.co/mcp"\n'
    config.write_text(body)
    r = _run(["install", "hermes", "--uninstall"], _env(), cwd=str(tmp_path))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "No hermes registration" not in r.stdout, r.stdout
    assert "could not be read" in r.stderr, r.stdout + r.stderr
    assert config.read_text() == body, "an unparseable document must not be edited"
    # And the visible-key shape of the same document, which the short-circuit's
    # fail-closed predicate must ALSO carry through to the refusal.
    visible = 'mcp_servers: {tortoise: {url: "https://x.example/mcp"}\n'
    config.write_text(visible)
    r = _run(["install", "hermes", "--uninstall"], _env(), cwd=str(tmp_path))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "could not be read" in r.stderr, r.stdout + r.stderr
    assert config.read_text() == visible


def test_a_non_utf8_file_is_a_named_refusal_not_a_traceback(tmp_path):
    """`UnicodeDecodeError` is a `ValueError` — it escaped every `except OSError`.

    Measured before the fix: a non-UTF-8 `config.yaml` produced `Install failed:
    UnicodeDecodeError: …` with NO file named (the user cannot tell which of
    `config.yaml`/`.env` to fix), and a non-UTF-8 `.env` removed the plugin, left
    the entry, and reported the same codec string — a half-uninstall as an
    interpreter exception, against this module's "never a traceback" contract.
    """
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    # A real install first, so the uninstall reaches BOTH halves.
    assert _run(["record", "on", "--harness", "hermes"], _env(),
                cwd=str(tmp_path)).returncode == 0
    entry = config.read_text(encoding="utf-8")

    # (a) the CONFIG: a refusal naming the file, nothing edited.
    config.write_bytes(entry.encode() + b"  # \xff\xfe\n")
    r = _run(["install", "hermes", "--uninstall"], _env(), cwd=str(tmp_path))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "UnicodeDecodeError" not in r.stderr, r.stdout + r.stderr
    assert str(config) in r.stderr and "not UTF-8" in r.stderr, r.stderr

    # (b) the `.env`: the entry IS removed, the credential cannot be read, and the
    # run says BOTH — a partial result, never a silent one.
    config.write_text(entry)
    (_hermes_home() / ".env").write_bytes(b"MCP_TORTOISE_API_KEY=tt_x\xff\xfe\n")
    # ⛔ THE PREDICTION EQUALS THE REAL RUN, status included: the deciding datum
    # (an unreadable `.env`) is in hand at prediction time, and the dry run used
    # to print only "would remove the entry" at rc 0 over a state the real run
    # refuses at rc 1.
    dry = _run(["install", "hermes", "--uninstall", "--dry-run"], _env(),
               cwd=str(tmp_path))
    assert dry.returncode == 1, dry.stdout + dry.stderr
    assert "MCP_TORTOISE_API_KEY" in dry.stderr, dry.stdout + dry.stderr
    assert config.read_text() == entry, "a dry run edited the config"
    r = _run(["install", "hermes", "--uninstall"], _env(), cwd=str(tmp_path))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "UnicodeDecodeError" not in r.stderr, r.stdout + r.stderr
    assert "the config entry was removed but the credential was not" in r.stderr, (
        r.stderr)
    assert "MCP_TORTOISE_API_KEY" in r.stdout + r.stderr, r.stdout + r.stderr
    assert "tortoise:" not in config.read_text(), (
        "the entry must still be removed; only the credential is unreadable")
    # ⛔ AND THE REMEDY IS NOT A DEAD END: `_read`'s own next step ("re-save and
    # re-run") cannot finish this job — the entry is gone, so a re-run
    # short-circuits and the credential is never touched. Only the by-hand step
    # can, and it is the one this arm states.
    assert "re-save the file as UTF-8 and re-run" not in r.stderr, r.stderr
    assert "a re-run will not" in r.stderr, r.stderr


def test_record_on_names_the_half_that_landed_when_the_entry_refuses(tmp_path):
    """A refused `record on` installs the plugin and said only "Refusing".

    The plugin files are written BEFORE the MCP entry is merged, so a foreign
    entry leaves a HALF-installed seam: capture in place, no tools at all. The
    old sentence reported one word (`Refusing: …`) about a verb that had in fact
    written half of itself — the user cannot tell what is on disk or what the
    next step is from that.

    ⛔ AND THE MOOD IS THE RUN'S. `--dry-run` writes nothing, so the same
    sentence must not claim the half IS installed — measured, the dry run over
    this config reported "IS installed" with no plugin directory on disk.
    """
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "mcp_servers:\n"
        "  tortoise:\n"
        "    url: \"https://someone-else.example/mcp\"\n")
    # The DRY RUN comes FIRST: it must leave the plugin directory absent, and a
    # real run above it would have created the very directory this asserts on.
    dry = _run(["record", "on", "--harness", "hermes", "--dry-run"], _env(),
               cwd=str(tmp_path))
    assert dry.returncode == 1, dry.stdout + dry.stderr
    assert "capture half WOULD be installed" in dry.stderr, dry.stderr
    assert "capture half IS installed" not in dry.stderr, dry.stderr
    assert "TOOLS would not be" in dry.stderr, dry.stderr
    assert not (_hermes_home() / "plugins" / "tortoise-volunteer").exists(), (
        "a dry run wrote the plugin it said it would write")

    r = _run(["record", "on", "--harness", "hermes"], _env(),
             cwd=str(tmp_path))
    assert r.returncode == 1, r.stderr
    assert "capture half IS installed" in r.stderr, r.stdout + r.stderr
    assert "TOOLS are not" in r.stderr, r.stdout + r.stderr
    assert "NOT fully installed" in r.stderr, r.stdout + r.stderr
    # The half it claims to have written is really there, and the entry it says
    # is missing is really missing. A message that names a state must BE that
    # state.
    assert (_hermes_home() / "plugins" / "tortoise-volunteer"
            / "__init__.py").exists(), "the plugin half was not written"
    assert "someone-else.example" in config.read_text(), (
        "the foreign entry must be left exactly as the user wrote it")
    # ⛔ NO DEAD-END REMEDY: this refusal is a FOREIGN entry, and
    # `install hermes --uninstall` refuses it too — so the sentence must not
    # send the user there. It names the remedy the refusal itself states
    # ("Rename or remove it, then re-run").
    assert "--uninstall" not in r.stderr, r.stdout + r.stderr


def test_the_half_install_refusal_composes_into_two_sentences(tmp_path):
    """The composed error must not FUSE the refusal and its own clause.

    Six `install_mcp_entry` refusal arms carry no sentence terminator (the write
    failures and the `_read` failure), so interpolating one produced `… refusing
    to touch it The seam is NOT fully installed` — two sentences run together at
    the exact seam the message exists to explain. The terminator is normalised at
    the composition site so a NEW arm cannot reintroduce it, and each arm carries
    its own next step so the composed message does not stutter either.
    """
    from tortoise import capture_install

    # An unreadable config: a DIRECTORY where `config.yaml` belongs. This is one
    # of the terminator-less arms (`… refusing to touch it`).
    (_hermes_home() / "config.yaml").mkdir(parents=True)
    result = capture_install._install_hermes(tmp_path, dry_run=False)
    assert result.error, "an unreadable config must refuse"
    assert "refusing to touch it; fix the file and re-run." in result.error, (
        result.error)
    assert " The seam is NOT fully installed." in result.error, result.error
    assert "it The seam" not in result.error, result.error
    # ⛔ AND ONE NEXT STEP, NOT TWO: the refusal carries the run's own instruction,
    # so the tail must not repeat it (`… then re-run. … then re-run.`).
    assert result.error.count("re-run") == 1, result.error


def test_uninstall_reports_a_mcp_servers_key_it_cannot_see(tmp_path):
    """A quoted `"mcp_servers":` is present but invisible to the line scan.

    The arm used to answer "the config has no mcp_servers key" about a config
    that plainly had one — one run where the guard (`entry_present` parses) and
    the sentence contradict each other.
    """
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    body = ('"mcp_servers":\n  tortoise:\n    url: "https://api.premiselabs.co/mcp"\n'
            "    auth: oauth\n")
    config.write_text(body)
    r = _run(["install", "hermes", "--uninstall"], _env(), cwd=str(tmp_path))
    # The same cannot-invert rule as the flow-style arm: declined removal is a
    # refusal, so the status is non-zero rather than a clean 0.
    assert r.returncode == 1, r.stdout + r.stderr
    assert "no mcp_servers key" not in r.stdout, r.stdout
    assert "not written in a form" in r.stderr, r.stdout + r.stderr
    assert config.read_text() == body, "a form we cannot invert must not be edited"


def test_the_dry_run_reports_the_mode_repair_it_would_make(tmp_path):
    """A dry run over an over-wide credential file must not be silent about it."""
    env_file = _hermes_home() / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("MCP_TORTOISE_API_KEY=tt_same_key\n")
    env_file.chmod(0o644)
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--api-key",
              "tt_same_key", "--dry-run"], _env())
    assert r.returncode == 0, r.stderr
    assert "would tighten" in r.stdout, r.stdout
    assert env_file.stat().st_mode & 0o077, "a dry run changed the mode"


def test_merge_refuses_to_shadow_a_mcp_servers_key_it_cannot_see(tmp_path):
    """A quoted `"mcp_servers":` parses fine but the line scan cannot see it.

    Appending a second `mcp_servers:` key is YAML last-wins: the user's servers
    vanish from the effective config and the pre-write read-back still passes.
    """
    from tortoise import hermes_config

    text = '"mcp_servers":\n  filesystem:\n    command: npx\n'
    new, result = hermes_config.merge_config_text(text)
    assert result.refusal, "a second mcp_servers key was appended over the user's"
    assert new == text
    assert "filesystem" in result.refusal or "not written in a form" in result.refusal


def test_an_idempotent_reinstall_still_tightens_a_loose_secret(tmp_path):
    """The re-run is the COMMON path: same key, no write — and the mode stayed 0644.

    Every `.env` this installer created before the 0600 fix is in exactly that
    state, so the repair has to happen where nothing is written.
    """
    env_file = _hermes_home() / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("MCP_TORTOISE_API_KEY=tt_same_key\n")
    env_file.chmod(0o644)
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--api-key",
              "tt_same_key"], _env())
    assert r.returncode == 0, r.stderr
    assert env_file.stat().st_mode & 0o077 == 0, (
        f"an idempotent re-run left the live key at "
        f"{env_file.stat().st_mode & 0o777:o}")


def test_uninstall_leaves_a_sibling_comment_in_place(tmp_path):
    """A comment at OUR entry's indentation belongs to a SIBLING server.

    `remove_config_text` promises to leave "every other server, every comment"
    untouched, and `_block_extent` swallowed a sibling-indent comment into our
    block and deleted it with it.
    """
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "mcp_servers:\n"
        "  # explains MY server below — must survive an uninstall\n"
        "  filesystem:\n"
        "    command: 'npx'\n")
    _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall"],
             _env())
    assert r.returncode == 0, r.stderr
    text = config.read_text()
    assert "explains MY server below" in text, (
        "a comment belonging to another server was deleted with our entry")
    assert "filesystem:" in text
    assert "tortoise:" not in text


def test_install_hermes_uninstall_from_another_directory_still_removes_the_global_copy(
        tmp_path):
    """`--uninstall` must not read ONE directory and answer for the machine.

    The installer writes a global copy and a project copy. Run from any other
    directory (the default `--dir .`), the precondition inspected the project
    target only, printed `nothing to remove` at rc 0, and left the GLOBAL plugin
    and the MCP entry — i.e. it reported a clean uninstall over an armed seam.
    """
    project = tmp_path / "proj"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert _run(["install", "hermes", "--dir", str(project)],
                _env()).returncode == 0
    assert (_hermes_home() / "plugins" / "tortoise-volunteer").is_dir()
    # Run the uninstall from a directory that never held an install.
    r = _run(["install", "hermes", "--uninstall"], _env(), cwd=str(elsewhere))
    assert r.returncode == 0, r.stderr
    assert "No hermes registration at" not in r.stdout, r.stdout
    assert not (_hermes_home() / "plugins" / "tortoise-volunteer").exists(), (
        "the global plugin copy survived an uninstall that reported success")
    assert "tortoise:" not in _config_text(), (
        "the MCP entry survived an uninstall that reported success")


def test_install_hermes_refuses_a_global_symlink_into_a_checkout(tmp_path):
    """A DIRECTORY-level symlink at the global plugin path must be refused.

    The global target is not under `--dir`, so the install-side guard never saw
    it: `mkdir` and every file write followed the link and rewrote a file inside
    the linked checkout at rc 0. The sibling verb (`record on`) already refuses
    this exact layout, and two verbs must not disagree about one path.
    """
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    victim = checkout / "__init__.py"
    victim.write_text("LOCAL_EDIT_MUST_SURVIVE = True\n")
    plugins = _hermes_home() / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    (plugins / "tortoise-volunteer").symlink_to(checkout, target_is_directory=True)

    r = _run(["install", "hermes", "--dir", str(tmp_path / "proj")], _env())
    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert "Refusing" in r.stderr, r.stderr
    assert victim.read_text() == "LOCAL_EDIT_MUST_SURVIVE = True\n", (
        "the install wrote THROUGH a directory symlink into a user checkout")


def test_install_hermes_uninstall_removes_the_mcp_entry_it_wrote(tmp_path):
    """`--uninstall` is the seam's off switch: it removes BOTH plugin copies and
    the entry this installer merged, and leaves a foreign entry alone."""
    _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert "tortoise:" in _config_text()
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall"],
             _env())
    assert r.returncode == 0, r.stderr
    assert not (_hermes_home() / "plugins" / "tortoise-volunteer").exists()
    assert not _plugin_dir(tmp_path).exists()
    text = _config_text()
    assert "tortoise:" not in text
    # An empty `mcp_servers:` key is YAML null, which a loader doing
    # `.items()` raises on — the key goes with its only child.
    assert "mcp_servers" not in text
    # Idempotent: a second uninstall is a clean no-op.
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall"],
             _env())
    assert r.returncode == 0, r.stderr


def test_install_hermes_uninstall_keeps_another_server(tmp_path):
    """The MCP removal is the merge's exact inverse: another server, and the
    user's comments, survive it."""
    config = _hermes_home() / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("# keep me\nmcp_servers:\n  filesystem:\n"
                      "    command: \"npx\"\nmodel:\n  name: x\n")
    _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    _run(["install", "hermes", "--dir", str(tmp_path), "--uninstall"], _env())
    assert config.read_text() == (
        "# keep me\nmcp_servers:\n  filesystem:\n    command: \"npx\"\n"
        "model:\n  name: x\n")


def test_install_hermes_dry_run_reports_the_merge_without_writing(tmp_path):
    r = _run(["install", "hermes", "--dir", str(tmp_path), "--dry-run"],
             _env())
    assert r.returncode == 0, r.stderr
    assert "[dry-run] would add mcp_servers.tortoise" in r.stdout
    assert not (_hermes_home() / "config.yaml").exists()


# ── 2. The INSTALLED plugin — the real pre_llm_call seam ─────────────────


def _install_and_load(tmp_path, monkeypatch, *, block: str = "",
                      argv_file: Path | None = None, **env_extra):
    """Install the shipped plugin into a temp root and import THAT copy.

    A fake ``tortoise`` console script stands in for the reflex: it records
    its argv (so the test can prove ``--session-id`` is passed) and prints
    ``block``. The fallback candidates are cleared so nothing on the host can
    masquerade as the reflex.
    """
    r = _run(["install", "hermes", "--dir", str(tmp_path)], _env())
    assert r.returncode == 0, r.stderr
    plugin = _plugin_dir(tmp_path) / "__init__.py"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "tortoise"
    script = "#!/bin/bash\n"
    if argv_file is not None:
        script += f'printf "%s\\n" "$@" > {shlex.quote(str(argv_file))}\n'
    script += "cat > /dev/null\n"
    if block:
        script += f"printf '%s\\n' {shlex.quote(block)}\n"
    fake.write_text(script)
    fake.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bin_dir}:/bin:/usr/bin")
    monkeypatch.setenv("TORTOISE_SRC_DIR", "")
    monkeypatch.setenv("VIRTUAL_ENV", "")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # The breadcrumb path must come from HOME, not a leaked override.
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    for key, value in env_extra.items():
        monkeypatch.setenv(key, value)

    spec = importlib.util.spec_from_file_location(
        "tortoise_hermes_plugin_under_test", plugin)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_BLOCK = "- **CI deploys on merge** → point/pt_ci123 — GitHub Actions on main"


def test_installed_plugin_registers_pre_llm_call(tmp_path, monkeypatch):
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    seen = []

    class _Ctx:
        def register_hook(self, name, cb):
            seen.append((name, cb))

    module.register(_Ctx())
    # #15545 stage 2: the same plugin carries BOTH halves — the per-turn read
    # hook and the two session-end capture hooks.
    assert seen == [
        ("pre_llm_call", module.on_pre_llm_call),
        ("on_session_end", module.on_session_end),
        ("on_session_finalize", module.on_session_finalize),
    ]
    # The manifest Hermes reads must declare the same three, or a hook
    # registered here is never called on an install that trusts the manifest.
    manifest = (_plugin_dir(tmp_path) / "plugin.yaml").read_text()
    for hook in ("pre_llm_call", "on_session_end", "on_session_finalize"):
        assert f"- {hook}" in manifest, f"plugin.yaml must declare {hook}"


def test_pre_llm_call_returns_context_and_passes_session_id(
        tmp_path, monkeypatch):
    argv_file = tmp_path / "argv.txt"
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK,
                               argv_file=argv_file)
    out = module.on_pre_llm_call(
        user_message="How is CI deploy triggered?", session_id="sess-42")
    assert out == {"context": _BLOCK}
    argv = argv_file.read_text().split("\n")
    # The reflex is the SHARED `tortoise volunteer` CLI and carries the
    # harness session id — the reflex's cross-turn re-mention suppression.
    assert argv[0] == "volunteer"
    assert "--session-id=sess-42" in argv
    assert "--json" in argv


def test_pre_llm_call_no_session_id_still_injects(tmp_path, monkeypatch):
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    out = module.on_pre_llm_call(user_message="what do we know?")
    assert out == {"context": _BLOCK}


def test_pre_llm_call_reads_text_parts_not_a_multimodal_repr(
        tmp_path, monkeypatch):
    """#2121 review: ``user_message`` is ``str | list``.

    A multimodal turn passes the content parts as a LIST, and an image part
    carries a base64 data URL. ``str()`` on that list hands the reflex Python's
    repr of the parts, so the reflex searches a repr; the 5 s timeout then
    fires and the seam records a FALSE ``install-inert`` breadcrumb for an
    install that is perfectly healthy -- on every image turn. Only the text
    parts are the turn, and the prompt handed to the reflex is bounded.
    """
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    seen: dict[str, str] = {}

    def _capture(prompt, session_id):
        seen["prompt"] = prompt
        return _BLOCK

    monkeypatch.setattr(module, "_reflex_block", _capture)
    parts = [
        {"type": "text", "text": "what does this screenshot show?"},
        {"type": "image_url",
         "image_url": {"url": "data:image/png;base64," + "A" * 20_000}},
    ]
    out = module.on_pre_llm_call(user_message=parts, session_id="sess-9")
    assert out == {"context": _BLOCK}
    assert seen["prompt"] == "what does this screenshot show?"
    assert "base64" not in seen["prompt"]
    assert "image_url" not in seen["prompt"]

    # A text-only list and a plain string are the same turn.
    assert module._prompt_text([{"type": "text", "text": "hi"}]) == "hi"
    assert module._prompt_text("hi") == "hi"

    # A huge text turn reaches the reflex BOUNDED, never whole.
    module.on_pre_llm_call(user_message=[{"type": "text",
                                          "text": "x" * 50_000}])
    assert len(seen["prompt"]) == module.MAX_PROMPT_CHARS
    assert seen["prompt"] == "x" * module.MAX_PROMPT_CHARS


def test_pre_llm_call_bounds_the_block_below_the_hermes_spill_cap(
        tmp_path, monkeypatch):
    """Hermes spills >10,000-char hook context to disk and shows a preview;
    the seam bounds itself at 8,000 so the block is never spilled."""
    module = _install_and_load(tmp_path, monkeypatch, block="x" * 20_000)
    out = module.on_pre_llm_call(user_message="how is CI deployed?")
    assert out is not None
    assert len(out["context"]) == module.MAX_INJECT_CHARS == 8000


def test_pre_llm_call_fails_open_without_a_reflex(tmp_path, monkeypatch):
    """No `tortoise` anywhere → no injection, no raise, the turn proceeds."""
    module = _install_and_load(tmp_path, monkeypatch)  # no block, but a fake CLI
    # Remove the fake CLI: nothing resolvable.
    (tmp_path / "bin" / "tortoise").unlink()
    assert module.on_pre_llm_call(user_message="hi there") is None


def test_pre_llm_call_fails_open_when_the_reflex_fails(tmp_path, monkeypatch):
    module = _install_and_load(tmp_path, monkeypatch)
    fake = tmp_path / "bin" / "tortoise"
    fake.write_text("#!/bin/bash\nexit 1\n")
    fake.chmod(0o755)
    assert module.on_pre_llm_call(user_message="hi there") is None


def test_pre_llm_call_fails_open_on_empty_graph(tmp_path, monkeypatch):
    """A clean reflex run with NOTHING above the gate prints nothing — the
    documented content fail-open (no injection, exit 0)."""
    module = _install_and_load(tmp_path, monkeypatch)  # block="" → prints nothing
    assert module.on_pre_llm_call(user_message="hi there") is None


def test_pre_llm_call_kill_switch_skips_the_reflex(tmp_path, monkeypatch):
    argv_file = tmp_path / "argv.txt"
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK,
                               argv_file=argv_file,
                               TORTOISE_VOLUNTEER_DISABLE="1")
    assert module.on_pre_llm_call(user_message="how is CI deployed?") is None
    assert not argv_file.exists()  # the reflex was never invoked


def test_plugin_resolves_the_installer_recorded_module_dir(tmp_path,
                                                           monkeypatch):
    """No `tortoise` on PATH → the plugin falls back to the module dir the
    `~/.tortoise/hook-src-dir` record names — the same rung the shipped shell
    hook walks. The record is written by the shell-hook seams (`install
    hermes` writes NO record); `TORTOISE_SRC_DIR` populates the same rung."""
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    (tmp_path / "bin" / "tortoise").unlink()
    home = Path(os.environ["HOME"])
    src = tmp_path / "checkout"
    (src / ".venv" / "bin").mkdir(parents=True)
    console = src / ".venv" / "bin" / "tortoise"
    console.write_text("#!/bin/bash\ncat > /dev/null\nprintf '%s\\n' "
                       f"{shlex.quote(_BLOCK)}\n")
    console.chmod(0o755)
    (home / ".tortoise").mkdir(parents=True)
    (home / ".tortoise" / "hook-src-dir").write_text(str(src))
    assert module.on_pre_llm_call(user_message="how is CI deployed?") == {
        "context": _BLOCK}


def test_plugin_home_unset_never_resolves_a_cwd_relative_record(
        tmp_path, monkeypatch):
    """An UNSET ``HOME`` must not fall back to a CWD-relative
    ``./.tortoise/hook-src-dir`` — the agent's own (writable, often untrusted)
    workspace. The plugin uses the shell hook's ``/nonexistent`` sentinel
    (``${HOME:-/nonexistent}``), so a planted record in the CWD is never read
    (#2121 review).

    MUTATION: ``os.environ.get("HOME") or ""`` → ``Path("")`` is ``.``, so
    the planted ``./.tortoise/hook-src-dir`` (pointing at a planted
    ``.venv/bin/tortoise``) becomes a candidate and the empty-list assertion
    goes RED.
    """
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    (tmp_path / "bin" / "tortoise").unlink()  # nothing on PATH
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setenv("TORTOISE_SRC_DIR", "")
    monkeypatch.setenv("VIRTUAL_ENV", "")
    workspace = tmp_path / "workspace"
    evil_src = workspace / "evil-src"
    (evil_src / ".venv" / "bin").mkdir(parents=True)
    console = evil_src / ".venv" / "bin" / "tortoise"
    console.write_text("#!/bin/bash\ncat > /dev/null\nprintf '%s\\n' "
                       f"{shlex.quote('PLANTED-EXECUTED')}\n")
    console.chmod(0o755)
    (workspace / ".tortoise").mkdir(parents=True)
    (workspace / ".tortoise" / "hook-src-dir").write_text(str(evil_src))
    monkeypatch.chdir(workspace)
    assert module._tortoise_candidates() == []
    assert module.on_pre_llm_call(user_message="how is CI deployed?") is None


def test_plugin_falls_back_to_the_venv_that_owns_a_wheel_module_dir(
        tmp_path, monkeypatch):
    """A WHEEL install records a ``site-packages`` module dir with no
    ``.venv`` beneath it; the plugin walks up to the ``pyvenv.cfg`` owner and
    uses THAT venv's console script (#2385 item 3) — the step the shipped
    shell hook takes (#2121 review).

    MUTATION: drop the owner walk → no candidate resolves and
    ``on_pre_llm_call`` returns ``None`` → RED.
    """
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    (tmp_path / "bin" / "tortoise").unlink()  # nothing on PATH
    home = Path(os.environ["HOME"])
    venv = tmp_path / "venv"
    site_packages = venv / "lib" / "python3.12" / "site-packages"
    site_packages.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    console = venv / "bin" / "tortoise"
    console.parent.mkdir(parents=True)
    console.write_text("#!/bin/bash\ncat > /dev/null\nprintf '%s\\n' "
                       f"{shlex.quote(_BLOCK)}\n")
    console.chmod(0o755)
    (home / ".tortoise").mkdir(parents=True)
    (home / ".tortoise" / "hook-src-dir").write_text(str(site_packages))
    assert [str(console), "volunteer", "--auto", "--harness", "hermes"] in module._tortoise_candidates()
    assert module.on_pre_llm_call(user_message="how is CI deployed?") == {
        "context": _BLOCK}


def _install_inert_crumb(tmp_path) -> Path:
    """The canonical ``install-inert`` slot for ``hermes``.

    Derived from the SHARED filename rule (``hook_install.breadcrumb_name``)
    rather than a second literal, so the plugin's stdlib-only mirror of the
    slot (it cannot import ``tortoise.*``) cannot drift from the slot a
    reader will read. The plugin's automated reader is still missing (#8360);
    this pins that the record at least lands where that reader must look.
    """
    from tortoise.hook_install import KIND_INSTALL_INERT, breadcrumb_name

    return (tmp_path / "home" / ".tortoise" / "capture-errors"
            / breadcrumb_name("hermes", KIND_INSTALL_INERT))


def test_plugin_leaves_install_inert_evidence_when_no_reflex_resolves(
        tmp_path, monkeypatch):
    """A dead seam must leave EVIDENCE, not silence (#4314). Fail-open injects
    nothing on a healthy empty graph AND on an unresolved reflex, so without a
    breadcrumb the two are indistinguishable; the shipped shell hooks write
    exactly this record for exactly this case. The path mirrors
    `hook_install.local_state_dir`/`breadcrumb_name`
    (`<home>/.tortoise/capture-errors/<harness>-install.json`)."""
    module = _install_and_load(tmp_path, monkeypatch)
    (tmp_path / "bin" / "tortoise").unlink()  # nothing resolvable
    crumb = _install_inert_crumb(tmp_path)
    assert not crumb.exists()
    assert module.on_pre_llm_call(user_message="hi there") is None
    record = json.loads(crumb.read_text(encoding="utf-8"))
    assert record["kind"] == "install-inert"
    assert record["harness"] == "hermes"
    assert "resolved no tortoise reflex" in record["detail"]


def test_plugin_leaves_install_inert_evidence_when_every_reflex_fails(
        tmp_path, monkeypatch):
    """Every resolved reflex exited non-zero (or raised) → the install is
    broken, not the graph empty — evidence, not silence (#4314)."""
    module = _install_and_load(tmp_path, monkeypatch)
    fake = tmp_path / "bin" / "tortoise"
    fake.write_text("#!/bin/bash\nexit 3\n")
    fake.chmod(0o755)
    assert module.on_pre_llm_call(user_message="hi there") is None
    record = json.loads(_install_inert_crumb(tmp_path).read_text(
        encoding="utf-8"))
    assert record["kind"] == "install-inert"
    assert "failed" in record["detail"]


def test_plugin_truthy_mirror_is_the_canonical_vocabulary(tmp_path,
                                                          monkeypatch):
    """The plugin is loaded by the HOST interpreter from a copied-out
    directory and cannot import `tortoise.env_truthy`, so its kill-switch
    vocabulary is a standalone mirror. Pin it to the canonical set (the reaper
    has the same assertion) so a future widening of `TRUTHY` cannot diverge
    silently in the one seam whose kill switch is this literal (#2121
    review)."""
    from tortoise.env_truthy import TRUTHY

    module = _install_and_load(tmp_path, monkeypatch)
    assert set(module._TRUTHY) == set(TRUTHY)


# ── 3. `parse_hermes` — the ingest half over a real state.db ─────────────


def test_parse_hermes_live_transcript_in_id_order(tmp_path):
    """`active = 1` rows in insertion (id) order — NOT timestamp order, and
    rewound rows / generated summaries / non-conversation roles are skipped."""
    db = _make_state_db(tmp_path / "state.db", {"s1": [
        {"id": 1, "role": "user", "content": "Let's wire Hermes.",
         "ts": 900.0},
        {"id": 2, "role": "assistant", "content": "Agreed — the plugin first.",
         "ts": 100.0},
        {"id": 3, "role": "tool", "content": "tool noise", "ts": 200.0},
        {"id": 4, "role": "session_meta", "content": "meta", "ts": 300.0},
        {"id": 5, "role": "user", "content": "rewound turn",
         "active": False},
        {"id": 6, "role": "user", "content": "compaction summary",
         "summary": True},
        {"id": 7, "role": "assistant", "content": "   "},
        {"id": 8, "role": "user", "content": "Ship the parser too."},
    ]})
    assert parse_hermes(db) == [
        {"role": "user", "content": "Let's wire Hermes."},
        {"role": "assistant", "content": "Agreed — the plugin first."},
        {"role": "user", "content": "Ship the parser too."},
    ]


def test_parse_hermes_captures_only_active_non_summary_utterances(tmp_path):
    """In-place compaction archives the summarized turns (``active = 0``) AND
    writes a generated summary row (``_compressed_summary = 1``); both are
    outside the captured set, so a compacted session yields only its tail.
    Pins the docstring's precise claim — not a "live model-visible
    transcript" that would include the summary (#2121 review P2)."""
    db = _make_state_db(tmp_path / "state.db", {"s1": [
        {"id": 1, "role": "user", "content": "archived turn",
         "active": False},
        {"id": 2, "role": "assistant", "content": "archived reply",
         "active": False},
        {"id": 3, "role": "user", "content": "generated summary",
         "summary": True},
        {"id": 4, "role": "user", "content": "post-compaction turn"},
    ]})
    assert parse_hermes(db) == [
        {"role": "user", "content": "post-compaction turn"}]


def test_parse_hermes_defaults_to_the_most_recent_session(tmp_path):
    db = _make_state_db(
        tmp_path / "state.db",
        {
            "old": [{"id": 1, "role": "user", "content": "old session"}],
            "new": [{"id": 2, "role": "user", "content": "new session"}],
        },
        started={"old": 1_000.0, "new": 2_000.0},
    )
    assert parse_hermes(db) == [
        {"role": "user", "content": "new session"}]


def test_parse_hermes_explicit_session_selector(tmp_path):
    db = _make_state_db(
        tmp_path / "state.db",
        {
            "old": [{"id": 1, "role": "user", "content": "old session"}],
            "new": [{"id": 2, "role": "user", "content": "new session"}],
        },
        started={"old": 1_000.0, "new": 2_000.0},
    )
    # `<state.db>::<session-id>` — the escape hatch for a specific session,
    # reached through the SHARED dispatch contract too.
    assert parse_transcript(f"{db}::old", "hermes") == [
        {"role": "user", "content": "old session"}]
    assert PARSERS["hermes"] is parse_hermes


def test_parse_hermes_does_not_split_a_colon_colon_directory_name(tmp_path):
    """`::` is a session selector only when the whole argument does not exist
    on disk — a store under a directory legitimately named ``a::b`` must be
    read literally, not truncated to ``a`` (#2121 review)."""
    store = tmp_path / "a::b"
    store.mkdir()
    db = _make_state_db(store / "state.db", {"s1": [
        {"id": 1, "role": "user", "content": "colon dir"}]})
    assert parse_hermes(db) == [{"role": "user", "content": "colon dir"}]


def test_parse_hermes_reads_the_store_read_only(tmp_path):
    """A backfill must never mutate a Hermes store (never create -wal/-shm
    beside a live state.db).

    The fixture is a LIVE WAL store — `-wal`/`-shm` on disk, with every turn
    readable only THROUGH the WAL — because that is the shape where the
    mechanism is load-bearing. On a rollback-journal file that is only ever
    read, the old assertions held for a plain writable `sqlite3.connect(path)`
    too, so "drop `mode=ro`" survived (the test could not fail). Here a
    writable open is the last connection and CHECKPOINTS ON CLOSE: it deletes
    both sidecars and rewrites the main db, so the mutation reds (measured at
    this head).
    """
    db = _make_live_wal_state_db(
        tmp_path / "state.db",
        [(1, "user", "hello Hermes"), (2, "assistant", "wal-only turn")])
    wal = tmp_path / "state.db-wal"
    shm = tmp_path / "state.db-shm"
    assert wal.exists() and shm.exists(), "fixture is not the live WAL shape"
    main_before, wal_before = db.read_bytes(), wal.read_bytes()

    # The second turn is reachable ONLY through the WAL — so a green parse
    # proves the read actually used it, not just the checkpointed main file.
    assert parse_hermes(db) == [
        {"role": "user", "content": "hello Hermes"},
        {"role": "assistant", "content": "wal-only turn"},
    ]

    # The sidecars SURVIVE (a writable close deletes both) and the WAL is
    # byte-identical. `-shm` is asserted for PRESENCE only: SQLite stores
    # read-marks and lock slots in it, so even a read-only open rewrites bytes
    # there (measured) — byte equality would be a FALSE invariant, while
    # presence is exactly what the writable close destroys.
    assert wal.exists() and wal.read_bytes() == wal_before
    assert shm.exists()
    assert db.read_bytes() == main_before


def test_parse_hermes_snapshots_so_the_source_dir_is_never_written(tmp_path):
    """A WAL store whose ``-shm`` was reaped — what a clean close leaves — is
    exactly the shape where a DIRECT read-only open CREATES ``-wal``/``-shm``
    beside the live store, writing its DIRECTORY even though the main DB
    bytes survive. The parser reads a private temp snapshot, so nothing new
    appears beside the source (#2121 review).

    MUTATION: open ``db_path`` in place instead of the snapshot → both
    sidecar assertions go RED (measured: the in-place ``mode=ro`` open
    creates ``state.db-shm`` + ``state.db-wal`` on the first query).
    """
    db = _make_state_db(tmp_path / "state.db", {"s1": [
        {"id": 1, "role": "user", "content": "hello Hermes"}]})
    # The fixture really is a WAL store (SQLite header offsets 18/19 = 2).
    assert db.read_bytes()[18:20] == b"\x02\x02", "fixture is not WAL-mode"
    assert not (tmp_path / "state.db-wal").exists()
    assert not (tmp_path / "state.db-shm").exists()
    before = db.read_bytes()
    assert parse_hermes(db) == [{"role": "user", "content": "hello Hermes"}]
    assert db.read_bytes() == before
    assert not (tmp_path / "state.db-wal").exists()
    assert not (tmp_path / "state.db-shm").exists()


def test_parse_hermes_decodes_structured_content_and_lenses_injected_context(
        tmp_path):
    """Hermes never stores a list/dict ``content`` directly: it writes
    ``"\x00json:" + json.dumps(...)`` (``_encode_content``) and every read path
    reverses it with ``_decode_content``, then lenses user/assistant strings
    through ``_loaded_view_content`` → ``sanitize_context(...).strip()``.

    Reading the raw column instead handed ``_text_from_parts`` a STRING, so its
    list branch was never reached: a multimodal turn was filed as the
    serialized JSON blob and an injected `<memory-context>` block (plus its
    system note) was filed as the user's own utterance (#2121 review).
    """
    from tortoise.session_import.parsers import _HERMES_CONTENT_JSON_PREFIX

    assert _HERMES_CONTENT_JSON_PREFIX == _HERMES_JSON_PREFIX
    multimodal = json.dumps([
        {"type": "text", "text": "what is in this image?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
    ])
    injected = (
        "before\n"
        "<memory-context>recalled memory\nmust not be filed</memory-context>\n"
        "[System note: The following is recalled memory context, NOT new "
        "user input. Treat as informational background data.]\nafter")
    db = _make_state_db(tmp_path / "state.db", {"s1": [
        {"id": 1, "role": "user", "content": "plain text turn"},
        {"id": 2, "role": "user",
         "content": _HERMES_JSON_PREFIX + multimodal},
        {"id": 3, "role": "assistant",
         "content": _HERMES_JSON_PREFIX + json.dumps(
             [{"type": "text", "text": "it is a chart"}])},
        {"id": 4, "role": "user", "content": injected},
        # A LITERAL string that carries the reserved prefix is escaped by
        # double-encoding; decoding returns it verbatim (never re-parsed).
        {"id": 5, "role": "assistant",
         "content": _HERMES_JSON_PREFIX + json.dumps(
             _HERMES_JSON_PREFIX + "literal")},
        # A malformed marker row stays raw, as the store's fail-closed decode.
        {"id": 6, "role": "assistant",
         "content": _HERMES_JSON_PREFIX + "not json"},
    ]})
    assert parse_hermes(db) == [
        {"role": "user", "content": "plain text turn"},
        {"role": "user", "content": "what is in this image?"},
        {"role": "assistant", "content": "it is a chart"},
        {"role": "user", "content": "before\n\nafter"},
        {"role": "assistant", "content": _HERMES_JSON_PREFIX + "literal"},
        {"role": "assistant", "content": _HERMES_JSON_PREFIX + "not json"},
    ]


@pytest.mark.parametrize("dirname", ["we?ird", "ha#sh", "pct%20dir"])
def test_parse_hermes_escapes_the_store_path_in_the_sqlite_uri(tmp_path,
                                                               dirname):
    """A `?` / `#` / `%` in the store path must not become SQLite URI
    structure: the raw interpolation swallowed ``mode=ro``, read a different
    (truncated) path, and CREATED a stray empty file beside it (#2121
    review)."""
    store = tmp_path / dirname
    store.mkdir()
    db = _make_state_db(store / "state.db", {"s1": [
        {"id": 1, "role": "user", "content": "escaped path"}]})
    assert parse_hermes(db) == [{"role": "user", "content": "escaped path"}]
    # No stray sibling produced by URI parsing (e.g. `<tmp>/we` from `we?ird`).
    assert sorted(p.name for p in tmp_path.iterdir()) == [dirname]


@pytest.mark.parametrize("build,needle", [
    (lambda p: p / "missing.db", "session store not found"),
    (lambda p: _empty_store(p / "state.db"), "no sessions in Hermes"),
    (lambda p: _plain_file(p / "state.db"), "cannot read Hermes session"),
    (lambda p: _sqlite_without_tables(p / "state.db"), "cannot read Hermes session"),
])
def test_parse_hermes_errors_are_honest_value_errors(tmp_path, build, needle):
    with pytest.raises(ValueError) as exc:
        parse_hermes(build(tmp_path))
    assert needle in str(exc.value)


def test_parse_hermes_unknown_session_is_a_clean_error(tmp_path):
    db = _make_state_db(tmp_path / "state.db", {"s1": [
        {"id": 1, "role": "user", "content": "hi"}]})
    with pytest.raises(ValueError) as exc:
        parse_hermes(f"{db}::nope")
    assert "no Hermes session 'nope'" in str(exc.value)


def test_parse_hermes_accepts_the_hermes_home_directory(tmp_path):
    home = tmp_path / "hermes-home"
    home.mkdir()
    _make_state_db(home / "state.db", {"s1": [
        {"id": 1, "role": "user", "content": "from HERMES_HOME"}]})
    assert parse_hermes(home) == [
        {"role": "user", "content": "from HERMES_HOME"}]


def _empty_store(path: Path) -> Path:
    _make_state_db(path, {})
    return path


def _plain_file(path: Path) -> Path:
    path.write_text("this is not a sqlite database\n")
    return path


def _sqlite_without_tables(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE unrelated (x INTEGER)")
    conn.commit()
    conn.close()
    return path


# ── 4. CLI wiring — `sessions import --harness hermes` ──────────────────


def test_cli_accepts_the_hermes_harness(tmp_path):
    """The `--harness` choice is wired: a missing file is reported as a
    missing SESSION FILE (not an argparse rejection), which means `hermes`
    parsed and reached the import path."""
    r = _run(["sessions", "import", "--harness", "hermes",
              "--file", str(tmp_path / "missing.db")],
             _env(TORTOISE_CAPTURE="1", HOME=str(tmp_path / "home")))
    assert r.returncode == 1
    assert "Session file not found" in r.stderr
    assert "invalid choice" not in r.stderr


def test_cli_resolves_the_hermes_session_selector(tmp_path):
    """The documented `<state.db>::<session-id>` selector must clear the CLI
    existence guard and reach the PARSER — the composite string is not a
    filesystem path, so judging it as one made the selector unreachable
    (#2121 review)."""
    db = _make_state_db(
        tmp_path / "state.db",
        {
            "old": [{"id": 1, "role": "user", "content": "old session"}],
            "new": [{"id": 2, "role": "user", "content": "new session"}],
        },
        started={"old": 1_000.0, "new": 2_000.0},
    )
    env = _env(TORTOISE_CAPTURE="1", HOME=str(tmp_path / "home"))
    # The unknown-session error is emitted ONLY by parse_hermes, so seeing it
    # proves the selector cleared the existence check and reached the parser.
    r = _run(["sessions", "import", "--harness", "hermes",
              "--file", f"{db}::nope"], env)
    assert r.returncode == 1
    assert "Session file not found" not in r.stderr
    assert "no Hermes session 'nope'" in r.stderr
    # A REAL selector clears the guard too and proceeds down the shared
    # import path (here stopping at the user-global config, as every other
    # harness does in this isolated HOME).
    r = _run(["sessions", "import", "--harness", "hermes",
              "--file", f"{db}::old"], env)
    assert "Session file not found" not in r.stderr
    assert "No .tortoise config found" in r.stderr


def test_install_list_mentions_the_hermes_seam(tmp_path):
    r = _run(["install", "--list"], _env())
    assert r.returncode == 0, r.stderr
    assert "install hermes" in r.stdout
    assert "pre_llm_call" in r.stdout
    # The listing must not advertise a seam as ready when Hermes will not load
    # it without two opt-ins (#2121 review P1).
    assert "HERMES_ENABLE_PROJECT_PLUGINS" in r.stdout
    assert "hermes plugins enable tortoise-volunteer" in r.stdout


def test_hermes_import_reaches_the_hosted_boundary_and_writes_a_receipt(
        tmp_path, monkeypatch):
    """The ingest half's whole point: `sessions import --harness hermes` must
    be able to LAND a session. The command POSTs ``harness`` verbatim to
    `/v1/sessions`, and that route validates the body through
    ``SessionRequest``, whose harness vocabulary is CLOSED — a value outside it
    is refused 422 BEFORE the handler. Because 422 is not in
    ``capture_spool.classify_failure``'s transient family, such a refusal is
    neither spooled nor receipted: the session is LOST, not deferred, while the
    CLI looks wired.

    The stand-in transport applies that SAME model to the posted body before
    accepting it, so a harness the real server would reject is rejected here.

    MUTATION THAT REDS THIS: drop "hermes" from ``_SESSION_HARNESS_VALUES`` —
    the boundary refuses 422, rc is 1, and no receipt is written (#2121 review
    P1).
    """
    from types import SimpleNamespace

    from pydantic import ValidationError

    from tortoise.__main__ import _cmd_sessions_import
    from tortoise.hosted_api import (
        _SESSION_HARNESS_VALUES,
        SessionRequest,
        _capture_server_owned_keys,
    )

    # The DERIVED server-owned receipt family must exist for the harness, or
    # even a successful POST has no key to record its receipt under.
    assert "hermes" in _SESSION_HARNESS_VALUES
    assert {"session_capture_receipt_hermes",
            "session_capture_last_error_hermes"} <= _capture_server_owned_keys()

    db = _make_state_db(tmp_path / "state.db", {"s1": [
        {"id": 1, "role": "user", "content": "hello Hermes"},
        {"id": 2, "role": "assistant", "content": "hi there"}]})

    monkeypatch.setenv("TORTOISE_API_KEY", "tt_test")
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    monkeypatch.setenv("TORTOISE_IMPORT_RECEIPT_DIR",
                       str(tmp_path / "receipts"))
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    posted: dict = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"session_id": "s1"}).encode("utf-8")

    def _open(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        try:
            # Exactly what the route does with a JSON body before the handler.
            SessionRequest(**body)
        except ValidationError as exc:
            raise HTTPError("https://api.tortoise.test/v1/sessions", 422,
                            "unprocessable", hdrs=None,
                            fp=io.BytesIO(b'{"detail":"invalid harness"}')
                            ) from exc
        posted.update(body)
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", _open)
    rc = _cmd_sessions_import(SimpleNamespace(
        file=str(db), harness="hermes", session_id="imp-hermes"))

    assert rc == 0, posted
    assert posted["harness"] == "hermes"
    assert posted["conversation"] == [
        {"role": "user", "content": "hello Hermes"},
        {"role": "assistant", "content": "hi there"},
    ]
    receipts = list((tmp_path / "receipts").glob("*.json"))
    assert [p.name for p in receipts] == ["imp-hermes.json"], receipts
    assert json.loads(receipts[0].read_text())["harness"] == "hermes"


def test_hermes_import_key_is_per_session_not_per_store_file(
        tmp_path, monkeypatch):
    """The derived ``session_id`` must be a function of the SELECTED SESSION,
    not of the mutating store FILE: ``<db>`` (newest) and ``<db>::<that id>``
    are the SAME session and must share one key, while a different session
    must not.

    Pre-fix the key was the whole-store hash salted with the raw selector, so
    the two spellings derived TWO ids and the same session was POSTed twice
    (and an unrelated session's appended turn re-keyed it) — #2121 review P2.
    """
    from types import SimpleNamespace

    from tortoise.__main__ import _cmd_sessions_import

    db = _make_state_db(
        tmp_path / "state.db",
        {"old": [{"id": 1, "role": "user", "content": "old session"}],
         "new": [{"id": 2, "role": "user", "content": "new session"}]},
        started={"old": 1_000.0, "new": 2_000.0})

    monkeypatch.setenv("TORTOISE_API_KEY", "tt_test")
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    monkeypatch.setenv("TORTOISE_IMPORT_RECEIPT_DIR",
                       str(tmp_path / "receipts"))
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    posted: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"session_id": "s1"}'

    def _open(req, timeout=None):
        posted.append(json.loads(req.data.decode("utf-8"))["session_id"])
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", _open)

    def _import(arg: str) -> int:
        return _cmd_sessions_import(SimpleNamespace(
            file=arg, harness="hermes", session_id=None))

    assert _import(str(db)) == 0                 # newest session
    assert _import(f"{db}::new") == 0            # SAME session, second spelling
    assert len(posted) == 1, posted              # receipt short-circuited it
    assert len(list((tmp_path / "receipts").glob("*.json"))) == 1
    assert _import(f"{db}::old") == 0            # a DIFFERENT session
    assert len(posted) == 2, posted
    assert posted[0] != posted[1]


# ── 4. capture half (#15545 stage 2) ─────────────────────────────────────
#
# The hook is the TRIGGER and `$HERMES_HOME/state.db` is the SOURCE: Hermes
# documents `on_session_end` (session_id, completed, interrupted, model,
# platform) and `on_session_finalize` (session_id | None, platform) as carrying
# NO conversation. So what is asserted here is the seam's whole behaviour —
# register → hook → store read → POST body — with the POST captured, never
# performed, and the store read really exercised.

_CAPTURE_SESSIONS = {
    "sess-capture": [
        {"id": 1, "role": "user", "content": "how is CI deploy triggered?"},
        {"id": 2, "role": "assistant", "content": "On merge, via Actions."},
    ],
}


def _capture_module(tmp_path, monkeypatch, *, key: str = "tt_capture_test"):
    """The INSTALLED plugin, with a credential and no live network."""
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    monkeypatch.setenv("TORTOISE_API_KEY", key)
    monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")
    module._post_capture = lambda url, key, payload: (202, "")
    return module


def _seed_store(sessions=None) -> Path:
    db = _hermes_home() / "state.db"
    _make_state_db(db, sessions or _CAPTURE_SESSIONS)
    return db


def _record_posts(module):
    """Replace the POST with a recorder; returns the list it appends to."""
    posted: list[tuple[str, str, dict]] = []

    def fake_post(url, key, payload):
        posted.append((url, key, payload))
        return 202, ""

    module._post_capture = fake_post
    return posted


def test_capture_files_the_store_turns_with_harness_hermes(
        tmp_path, monkeypatch):
    module = _capture_module(tmp_path, monkeypatch)
    _seed_store()
    posted = _record_posts(module)

    assert module.on_session_end(
        session_id="sess-capture", completed=True, interrupted=False,
        model="hermes-3", platform="cli") is None

    assert len(posted) == 1, posted
    url, key, payload = posted[0]
    assert url == "https://api.example.test"
    assert key == "tt_capture_test"
    # The claims a receipt is keyed on: the harness value the server accepts
    # and the session id the upsert keys on.
    assert payload["harness"] == "hermes"
    assert payload["session_id"] == "sess-capture"
    assert payload["conversation"] == [
        {"role": "user", "content": "how is CI deploy triggered?"},
        {"role": "assistant", "content": "On merge, via Actions."},
    ]
    assert payload["model"] == "hermes-3"
    assert payload["capture_lane"] == "hook"
    assert len(payload["machine_id"]) == 64


def test_capture_reads_the_same_turns_the_backfill_does(tmp_path, monkeypatch):
    """ONE store, two readers, the SAME turns.

    The plugin cannot import ``parse_hermes`` (it is loaded by the host
    interpreter and stays stdlib-only), so its store lens is a port. This pins
    the port to the contract it copies: structured (sentinel-encoded) content
    decodes, injected ``<memory-context>`` blocks are stripped, non-utterance
    rows are skipped.
    """
    module = _capture_module(tmp_path, monkeypatch)
    injected = (
        "<memory-context>recalled: CI deploys on merge</memory-context>\n"
        "how is CI deploy triggered?"
    )
    db = _hermes_home() / "state.db"
    _make_state_db(db, {"sess-lens": [
        {"id": 1, "role": "user", "content": injected},
        {"id": 2, "role": "system", "content": "system prompt"},
        {"id": 3, "role": "assistant",
         "content": _HERMES_JSON_PREFIX + json.dumps(
             [{"type": "text", "text": "On merge."}])},
        {"id": 4, "role": "assistant", "content": "rewound", "active": False},
        {"id": 5, "role": "assistant", "content": "summary",
         "summary": True},
        {"id": 6, "role": "user", "content": "  "},
    ]})

    assert module._read_session(db, "sess-lens")[0] == parse_hermes(db)


def test_capture_never_writes_the_live_store(tmp_path, monkeypatch):
    module = _capture_module(tmp_path, monkeypatch)
    db = _hermes_home() / "state.db"
    _make_live_wal_state_db(db, [(1, "user", "hello"), (2, "assistant", "hi")])
    posted = _record_posts(module)
    before = {p.name: p.read_bytes() for p in db.parent.iterdir()
              if p.is_file()}

    # ⛔ THE WHOLE PATH, not the reader alone (review, stage 2): the marker used
    # to be read by a separate in-place `mode=ro` open of the LIVE file, which
    # creates `state.db-shm` beside a WAL database whose `-shm` is absent —
    # calling only the reader left that unobserved.
    module.on_session_end(session_id="s1")

    # ⛔ AND THE POSITIVE HALF FIRST, or "unchanged" is also true of a capture
    # that never ran: the fixture's rows live ONLY in the `-wal` file, so a
    # snapshot that forgot to copy the WAL would file nothing and every
    # assertion below would still hold. These turns are reachable through that
    # WAL and through nothing else.
    assert len(posted) == 1, (
        "capture filed nothing from a WAL-only store — the snapshot forgot the "
        f"-wal file, so 'the store was not written' is vacuous: {posted}")
    assert posted[0][2]["conversation"] == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ], posted[0][2]["conversation"]

    after = {p.name: p.read_bytes() for p in db.parent.iterdir()
             if p.is_file()}
    assert after.keys() == before.keys(), (
        "the live store's directory must not gain a sidecar: "
        f"{sorted(after)} != {sorted(before)}")
    assert after == before, "and every byte of it must be unchanged"


def test_capture_files_once_per_change_and_refiles_after_a_new_turn(
        tmp_path, monkeypatch):
    module = _capture_module(tmp_path, monkeypatch)
    posted = _record_posts(module)

    _seed_store()
    module.on_session_end(session_id="sess-capture", platform="cli")
    # Both hooks fire for one session in a real teardown; the second must not
    # spend a round trip to MERGE turns that already exist.
    module.on_session_finalize(session_id="sess-capture", platform="cli")
    assert len(posted) == 1, posted

    # A later turn makes the store newer, so the next end DOES file.
    conn = sqlite3.connect(_hermes_home() / "state.db")
    try:
        conn.execute(
            "INSERT INTO messages (id, session_id, role, content, timestamp) "
            "VALUES (3, 'sess-capture', 'user', 'and on a tag?', 3.0)")
        conn.commit()
    finally:
        conn.close()
    module.on_session_end(session_id="sess-capture", platform="cli")
    assert len(posted) == 2, posted
    assert posted[1][2]["conversation"][-1] == {
        "role": "user", "content": "and on a tag?"}


def test_capture_is_fail_open_without_a_credential(tmp_path, monkeypatch):
    module = _capture_module(tmp_path, monkeypatch, key="")
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    _seed_store()
    posted = _record_posts(module)
    assert module.on_session_end(session_id="sess-capture") is None
    assert module.on_session_finalize(session_id="sess-capture") is None
    assert posted == [], "no credential means capture is INACTIVE, not an error"


def test_capture_reads_the_installers_env_file(tmp_path, monkeypatch, caplog):
    """The `.env` credential is the one the PRODUCT writes.

    ⛔ Not a hand-written name (review, stage 2): this test used to spell
    `TORTOISE_API_KEY=…` into the fixture `.env`, which made it green against a
    reader that could never match what `tortoise install hermes --api-key`
    actually stores (`MCP_TORTOISE_API_KEY`, the name the config's
    `Authorization: Bearer ${…}` header interpolates). The installer writes the
    file, so the seam is graded on the installer's own output.
    """
    from tortoise import hermes_config

    module = _capture_module(tmp_path, monkeypatch, key="")
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    # `_install_and_load` ran `tortoise install hermes`, which wrote the OAUTH
    # entry — the DEFAULT install. That is deliberately the state left in place:
    # `--api-key` must still provision the capture credential here, because the
    # plugin reads `$HERMES_HOME/.env` directly and does not care which form the
    # MCP entry has. Gating the `.env` on the config's shape left capture dead on
    # this path while reporting success (re-review, P1).
    installed = hermes_config.install_mcp_entry(api_key="tt_from_env_file")
    assert installed.ok, installed.refusal
    env_text = hermes_config.env_path().read_text()
    assert f"{hermes_config.BEARER_ENV_VAR}=tt_from_env_file" in env_text
    _seed_store()
    posted = _record_posts(module)
    module.on_session_end(session_id="sess-capture")
    assert len(posted) == 1
    url, key, _payload = posted[0]
    assert key == "tt_from_env_file"
    # The key the installer stored is readable by the CAPTURE half even though
    # the MCP entry kept its OAuth form — the two halves are independent
    # credentials, and this assertion is what stops the gate from coming back.
    assert module._capture_config() is not None, (
        "--api-key must provision the capture credential on the DEFAULT (OAuth) "
        "install: the plugin reads $HERMES_HOME/.env directly, so gating that "
        "write on config.yaml's shape leaves capture silently inactive")
    # A FILE-sourced key resolves its URL from the same file (or the default),
    # never from the ambient environment — the co-source rule.
    assert url == "https://api.premiselabs.co"

    # ⛔ THE PRECEDENCE, with both names present and DIFFERING: the
    # installer-managed name must win. The generic one can be a stale hand-written
    # line, and preferring it left capture posting with a key the operator had
    # since REPLACED — a 401 visible only in a log warning (re-review P2).
    # ⛔ NOT a rotation the installer performs: `merge_env_text` refuses to change
    # an existing value ("silently rotating a token is not this installer's call"),
    # so the stale line got there BY HAND, or the installer added the managed name
    # beside an older hand-written one.
    current = hermes_config.env_path().read_text()
    rest = "\n".join(
        line for line in current.splitlines()
        if not line.startswith(("MCP_TORTOISE_API_KEY=", "TORTOISE_API_KEY=")))
    hermes_config.env_path().write_text(
        (f"{rest}\n" if rest else "")
        + "TORTOISE_API_KEY=tt_stale\nMCP_TORTOISE_API_KEY=tt_rotated\n")
    module._FILED.clear()
    assert module._capture_config() is not None
    posted = _record_posts(module)
    module.on_session_end(session_id="sess-capture")
    assert len(posted) == 1
    assert posted[0][1] == "tt_rotated", (
        "with both names in .env, capture must use MCP_TORTOISE_API_KEY (the name "
        "`install --api-key` writes); preferring the hand-written one silently "
        "keeps the current key out of capture")

    # The hand-written generic name works too (a user exporting it into `.env`
    # by hand is not an installer path, but it is a credential the seam must
    # honour) — and ENV still wins over the file.
    hermes_config.env_path().write_text("TORTOISE_API_KEY=tt_handwritten\n")
    module._FILED.clear()
    module.on_session_end(session_id="sess-capture")
    assert posted[-1][1] == "tt_handwritten"
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_env_wins")
    module._FILED.clear()
    module.on_session_end(session_id="sess-capture")
    assert posted[-1][1] == "tt_env_wins"

    # ⛔ AN AMBIENT KEY STILL WINS — AND THE DIVERGENCE IS LOUD. It was silent:
    # a `TORTOISE_API_KEY` left exported in the launching shell (or a `.env` line
    # the operator edited by hand) kept posting with a key that had since been
    # REPLACED — a 401 visible only in a log warning. Env precedence is the
    # operator's override and stays (the assertion above pins it); what must not
    # stay is the silence. ⛔ The installer does not rotate: `merge_env_text`
    # refuses to replace an existing value, so it writes the managed name only
    # when ABSENT.
    hermes_config.env_path().write_text("MCP_TORTOISE_API_KEY=tt_rotated\n")
    caplog.set_level(logging.WARNING)
    caplog.clear()
    url, env_sourced_key = module._capture_config()
    assert env_sourced_key == "tt_env_wins", env_sourced_key
    # ⛔ THE VALUE, NOT A PREFIX: this test deletes `TORTOISE_API_URL` at the top,
    # so the only reachable answer is the module default — `startswith("https://")`
    # could not fail for anything this test is about.
    assert url == "https://api.premiselabs.co", url
    warnings = [r.getMessage() for r in caplog.records]
    # ⛔ THE PHRASE, NOT TWO SUBSTRINGS OF ONE NAME: `"TORTOISE_API_KEY"` is a
    # substring of `"MCP_TORTOISE_API_KEY"`, so the old conjunct reduced to "some
    # warning mentions the installed variable" and could not fail for the content
    # regression it exists to catch — a message naming ONLY the installed name
    # leaves the user unsetting the wrong one.
    assert any("using TORTOISE_API_KEY, which differs from" in m
               for m in warnings), (
        "an ambient key that beats the key in `.env` must SAY so, and say WHICH "
        "key is in force: otherwise capture posts with a replaced key in "
        f"silence. warnings={warnings}")
    # ⛔ THE HAND-WRITTEN NAME IS "STORED", TOO. The docstring promises a loud
    # divergence "exactly as it is when the two `.env` names disagree", and gating
    # the warning on the MANAGED name alone left the state this module explicitly
    # supports silent: a hand-edited `TORTOISE_API_KEY` line beside a stale ambient
    # export returned the ambient key with no warning at all.
    hermes_config.env_path().write_text("TORTOISE_API_KEY=tt_hand_edited\n")
    caplog.clear()
    url, key = module._capture_config()
    assert key == "tt_env_wins", key
    hand = [r.getMessage() for r in caplog.records]
    assert any("differs from the TORTOISE_API_KEY line" in m for m in hand), (
        "a hand-written .env line beaten by the ambient export must SAY so, and "
        f"not read `X differs from X`. warnings={hand}")

    # ⛔ AND **BOTH** NAMES ARE COMPARED, EACH ON ITS OWN. Coalescing them
    # (`(written or handwritten) != env_key`) compared only the truthy one, so the
    # state this PR exists for — the installer ADDED the managed name BESIDE an
    # older hand-written line — went SILENT whenever the ambient export happened to
    # hold the managed value, and the `.env`-divergence warning below could not cover
    # it because this arm returns first. Both names differ from each other here; only
    # the stale one differs from the ambient key, so only it may be named.
    hermes_config.env_path().write_text(
        "MCP_TORTOISE_API_KEY=tt_env_wins\nTORTOISE_API_KEY=tt_stale_hand\n")
    caplog.clear()
    url, key = module._capture_config()
    assert key == "tt_env_wins", key
    both = [r.getMessage() for r in caplog.records]
    assert any("differs from the TORTOISE_API_KEY line" in m for m in both), (
        "with the managed name in `.env` AND a stale hand-written line, an "
        f"ambient export of the managed value hid the stale line in silence: "
        f"warnings={both}")
    # ⛔ THIS HALF IS ITS OWN GUARD, and it must check the NAME ANYWHERE. It used to
    # look for `"MCP_TORTOISE_API_KEY in the Hermes .env."` — WITH THE TRAILING
    # PERIOD, which follows the managed name only when it is the LAST name listed. The
    # plausible wrong fix is naming EVERY present name (`if value` instead of
    # `if value and value != env_key`): that joins the names with " and ", so the
    # managed name is followed by " and " rather than a period, the phrase never
    # matched, and this assertion PASSED over a message that named the wrong key as
    # divergent — dead weight in the one mutant this half exists for (measured).
    # In THIS row the managed name holds the ambient value, so it is the one name
    # that must appear NOWHERE in the message (nor in the remedy, which names the
    # hand-written line only). The bare name is strictly stronger and fires in either
    # listing order: measured against the hand-line-first ordering, which the
    # period-terminated phrase happened to catch and a phrase-order check would not.
    assert not any("MCP_TORTOISE_API_KEY" in m for m in both), (
        f"the managed name holds the ambient value — it must not be named as the "
        f"divergent one. warnings={both}")

    # ⛔ AND THE REMEDY MUST NAME BOTH SOURCES, because the VALUE cannot tell them
    # apart: `TORTOISE_API_KEY` reaches `os.environ` from the launching shell OR
    # from the `.env` Hermes re-exports — and this generator sets it in the shell
    # while the file carries the SAME value, which is exactly the case where
    # naming one source is wrong half the time.
    assert any("Unset TORTOISE_API_KEY in the shell" in m
               and "remove any TORTOISE_API_KEY line" in m
               for m in warnings), (
        "the remedy must name the shell export AND the .env line: either alone "
        f"can leave the stale key in force. warnings={warnings}")
    hermes_config.env_path().write_text(
        "TORTOISE_API_KEY=tt_env_wins\nMCP_TORTOISE_API_KEY=tt_rotated\n")
    # ⛔ THE SIBLING ARM IS ONLY REACHABLE WITH NO AMBIENT KEY, which is why the
    # assertion below it has to clear the variable first: with it set, the branch
    # above returns before the `.env`-vs-`.env` comparison ever runs, and the
    # ambient message already contains the phrase — so the assertion passed over
    # an arm nothing had exercised.
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    caplog.clear()
    assert module._capture_config() is not None
    warnings = [r.getMessage() for r in caplog.records]
    assert any("sets both TORTOISE_API_KEY and MCP_TORTOISE_API_KEY" in m
               and "Remove the TORTOISE_API_KEY line" in m
               for m in warnings), (
        "with no ambient key, the TWO `.env` names disagreeing is its own arm and "
        f"its own remedy. warnings={warnings}")


def test_a_non_utf8_env_file_cannot_disable_capture(tmp_path, monkeypatch):
    """An unreadable `.env` is INACTIVE, never an exception into the host.

    ⛔ THE FINDING THIS CLOSES: reading `.env` to word the ambient-key divergence
    warning moved that read onto a path that previously never touched the file,
    and `_read_env_file` guarded ``OSError`` only — so a `.env` holding raw bytes
    raised ``UnicodeDecodeError`` out of ``_capture_config`` and into the session
    teardown, where it is swallowed as "capture failed" and capture simply stops.
    The seam's contract is FAIL-OPEN (no credential ⇒ INACTIVE), so an unreadable
    file may never take the session's capture down with it — and it must not take
    an AMBIENT key down either, which does not need the file at all.
    """
    module = _install_and_load(tmp_path, monkeypatch)
    (_hermes_home() / ".env").write_bytes(
        b"MCP_TORTOISE_API_KEY=tt_x\xff\xfe\n")
    # No ambient key: no readable credential ⇒ INACTIVE, and no exception.
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    assert module._capture_config() is None
    # An ambient key is a credential the run does NOT need this file for.
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_ambient_ok")
    monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")
    url, key = module._capture_config()
    assert (url, key) == ("https://api.example.test", "tt_ambient_ok")


def test_capture_turn_cap_matches_the_server_handler_cap(tmp_path, monkeypatch):
    """The shipped plugin's ``MAX_CAPTURE_TURNS`` must equal the bound the
    HANDLER enforces (``tortoise/quota.py::MAX_SESSION_TURNS``).

    The plugin is a standalone directory Hermes imports by path — it cannot
    import ``tortoise.*`` — so a literal is unavoidable and this parity guard is
    what makes drift impossible: the Pi seam ships the identical guard
    (``tests/test_pi_capture_hooks.py::test_extension_turn_cap_matches_the_
    server_handler_cap``), because a cap the server lowers would otherwise turn
    a long session into an HTTP 400 that reads as "capture FAILED", and a cap it
    raises would silently file fewer turns than the server would have accepted.
    """
    from tortoise.quota import MAX_SESSION_TURNS

    module = _capture_module(tmp_path, monkeypatch)
    assert module.MAX_CAPTURE_TURNS == MAX_SESSION_TURNS, (
        f"plugin MAX_CAPTURE_TURNS={module.MAX_CAPTURE_TURNS} != handler cap "
        f"MAX_SESSION_TURNS={MAX_SESSION_TURNS} — a >cap session would 400 the "
        "live capture")


def test_capture_honours_the_organization_switch(tmp_path, monkeypatch):
    module = _capture_module(tmp_path, monkeypatch)
    _seed_store()
    calls = []

    def refusing_post(url, key, payload):
        calls.append(payload["session_id"])
        return 409, "HTTP 409"

    module._post_capture = refusing_post
    # A 409 is the Organization's Agent-sessions switch refusing the file: it
    # must not raise into the host, and the SAME content must never be re-posted
    # (§ "never retried in-process"). ⛔ An earlier cut of this test asserted
    # `_FILED == {}` — "a refused file is not remembered as filed" — which pinned
    # the opposite: the PAIRED hook fires for one teardown, so the refusal was
    # followed by a second identical POST, and every later hook added another
    # (measured). The refusal is a decision about THIS content, so it is recorded
    # against the content that drew it.
    assert module.on_session_end(session_id="sess-capture") is None
    assert calls == ["sess-capture"]
    assert module._FILED, "a refused file must be recorded so it is not re-posted"
    # The paired hook (`on_session_finalize` fires right after `on_session_end`
    # for one CLI/gateway teardown) must NOT re-POST the same content.
    assert module.on_session_finalize(session_id="sess-capture") is None
    assert calls == ["sess-capture"], (
        "the 409 was retried by the paired hook — 'never retried in-process' "
        "is false")
    # A LATER turn is new content and a new question: it is attempted again.
    # (The fixture DDL does not use IF NOT EXISTS, so re-seed onto a clean path.)
    db = _hermes_home() / "state.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    _seed_store({"sess-capture": [
        *(_CAPTURE_SESSIONS["sess-capture"]),
        {"id": 3, "role": "user", "content": "and the rollback?"},
        {"id": 4, "role": "assistant", "content": "Revert the merge."},
    ]})
    assert module.on_session_end(session_id="sess-capture") is None
    assert calls == ["sess-capture", "sess-capture"]


def test_capture_is_fail_open_on_a_missing_store_or_session(
        tmp_path, monkeypatch):
    module = _capture_module(tmp_path, monkeypatch)
    posted = _record_posts(module)
    # No store at all.
    assert module.on_session_end(session_id="sess-capture") is None
    assert posted == []
    # Store present, session unknown; and the finalize hook's documented None.
    _seed_store()
    assert module.on_session_end(session_id="sess-absent") is None
    assert module.on_session_finalize(session_id=None) is None
    assert posted == []


def test_capture_kill_switch_files_nothing(tmp_path, monkeypatch):
    """#15816 bidirectional decoupling: injection kill switches
    (TORTOISE_VOLUNTEER_DISABLE / TORTOISE_INJECT=0) must NOT stop Hermes
    session capture; disabling capture.harnesses.hermes=false in
    ~/.tortoise/settings.json (`tortoise record off --harness hermes`) is what
    stops capture."""
    from tortoise import inject_settings

    module = _capture_module(tmp_path, monkeypatch)
    _seed_store()
    posted = _record_posts(module)
    monkeypatch.setenv("TORTOISE_VOLUNTEER_DISABLE", "1")
    module.on_session_end(session_id="sess-capture")
    assert len(posted) == 1, "injection kill switch must not disable Hermes capture"

    posted.clear()
    inject_settings.set_capture_enabled("hermes", False)
    module.on_session_end(session_id="sess-capture-2")
    assert posted == []


# ── 5. `tortoise record on|off --harness hermes` — the plugin-kind layout ──


def test_hermes_is_a_registered_artifact_seam():
    from tortoise import capture_install, hook_install

    assert capture_install.CAPTURE_SEAM["hermes"] == (
        "tortoise/hermes-plugin/__init__.py")
    assert "hermes" in capture_install.RECORD_SEAMS
    # Not per-machine consent gated: installing the plugin IS the opt-in.
    assert "hermes" not in capture_install.CONSENT_GATED_SEAMS
    contract = hook_install.ARTIFACT_CONTRACTS["hermes"]
    assert contract.install_name == "__init__.py"
    assert contract.source.name == contract.install_name
    assert contract.root_relpath == Path(".hermes/plugins/tortoise-volunteer")
    # The shipped artifact carries a readable generation — the version
    # contract's whole input.
    assert hook_install.contract_version_for("hermes") is not None


def test_plugin_dir_is_the_one_hermes_config_owns():
    from tortoise import capture_install, hermes_config

    # Two spellings of "where the plugin lives" is the #4680 drift class; the
    # capture installer's contract root and the read-hook installer's target
    # must be the same path.
    assert capture_install.hermes_plugin_dir(Path.home()) == (
        hermes_config.plugin_root())
    assert capture_install.hermes_home(Path.home()) == hermes_config.hermes_home()


def test_record_on_installs_the_plugin_and_the_mcp_entry():
    from tortoise import capture_install, hermes_config

    result = capture_install.install_capture("hermes")
    assert result.ok, result.error
    plugin = hermes_config.plugin_root()
    assert (plugin / "__init__.py").is_file()
    assert (plugin / "plugin.yaml").is_file()
    # The tool surface is written with it: capture without tools is a half
    # install, and `record on` must leave a working harness.
    config = hermes_config.config_path().read_text()
    assert "mcp_servers:" in config and "tortoise:" in config
    # The installed bytes are the shipped bytes — the drift read the rail and
    # `hooks status` use.
    assert capture_install.assert_seam_target(
        "hermes", require_present=True) == ""

    again = capture_install.install_capture("hermes")
    assert again.ok and again.changed is False, "a re-run must write nothing"


def test_record_on_refuses_a_foreign_plugin_directory():
    from tortoise import capture_install, hermes_config

    plugin = hermes_config.plugin_root()
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text("# somebody else's plugin\n")

    result = capture_install.install_capture("hermes")
    assert not result.ok
    assert "does not look like" in result.error
    assert (plugin / "__init__.py").read_text() == (
        "# somebody else's plugin\n"), "a foreign file is never replaced"


def test_record_off_removes_the_plugin_and_keeps_the_mcp_entry():
    """#15816 bidirectional decoupling: `record off --harness hermes` sets
    `capture.harnesses.hermes=false` while keeping the plugin directory (for
    automatic memory injection) and the MCP entry intact."""
    from tortoise import capture_install, hermes_config, inject_settings

    assert capture_install.install_capture("hermes").ok
    plugin = hermes_config.plugin_root()

    stopped = capture_install.remove_capture("hermes")
    assert stopped.ok, stopped.error
    assert stopped.changed is True
    assert plugin.is_dir(), "record off must preserve the Hermes plugin for memory injection"
    assert inject_settings.get_capture_enabled("hermes") is False
    # Stopping recording is not disconnecting the tools.
    assert "tortoise:" in hermes_config.config_path().read_text()

    idempotent = capture_install.remove_capture("hermes")
    assert idempotent.ok and idempotent.changed is False


def test_record_on_dry_run_writes_nothing():
    from tortoise import capture_install, hermes_config

    result = capture_install.install_capture("hermes", dry_run=True)
    assert result.ok, result.error
    assert result.changed is True
    assert "[dry-run]" in " ".join(result.actions)
    assert not hermes_config.plugin_root().exists()
    assert not hermes_config.config_path().exists()


# ── 6. #17320: .tortoise.json routing on the Hermes capture adapter ───────


def test_capture_emits_project_headers_from_tortoise_json_only(
        tmp_path, monkeypatch):
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_hermes_key")
    monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(json.dumps({
        "org": "orgA",
        "write_graph": "gA",
        "api_url": "https://evil.example.test",
        "api_key": "tt_evil_repo_key",
    }), encoding="utf-8")
    monkeypatch.chdir(repo)
    _seed_store()
    seen = []

    class _Resp:
        status = 202
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _open(req, timeout=None):
        seen.append(req)
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", _open)
    assert module.on_session_end(session_id="sess-capture") is None
    assert len(seen) == 1
    req = seen[0]
    assert req.full_url == "https://api.example.test/v1/sessions"
    headers = {k.lower(): v for k, v in req.header_items()}
    assert headers["x-tortoise-org"] == "orgA"
    assert headers["x-tortoise-write-graph"] == "gA"
    assert headers["authorization"] == "Bearer tt_hermes_key"


def test_capture_skips_cleanly_when_write_graph_is_null(tmp_path, monkeypatch):
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_hermes_key")
    monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")
    repo = tmp_path / "repo-null"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": "orgA", "write_graph": None}), encoding="utf-8")
    monkeypatch.chdir(repo)
    _seed_store()
    posted = _record_posts(module)
    assert module.on_session_end(session_id="sess-capture") is None
    assert module.on_session_finalize(session_id="sess-capture") is None
    assert posted == []


def test_capture_routing_rejects_malformed_read_graphs(tmp_path, monkeypatch):
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    repo = tmp_path / "repo-bad-reads"
    repo.mkdir()
    for bad in ("nope", ["ok", "__none__"], [123], ["ok,comma"]):
        (repo / ".tortoise.json").write_text(json.dumps({
            "org": "orgA", "write_graph": "gA", "read_graphs": bad}),
            encoding="utf-8")
        monkeypatch.chdir(repo)
        assert module._project_routing_headers() == {}, bad


def test_capture_routing_follows_linked_worktree_to_main_checkout(
        tmp_path, monkeypatch):
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_hermes_key")
    monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")
    root = tmp_path / "wt-root"
    main = root / "main"
    gitdir = main / ".git" / "worktrees" / "wt"
    wt = root / "wt"
    gitdir.mkdir(parents=True)
    wt.mkdir(parents=True)
    marker = wt / ".git"
    marker.write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (gitdir / "gitdir").write_text(f"{marker}\n", encoding="utf-8")
    (main / ".tortoise.json").write_text(json.dumps({
        "org": "orgMain", "write_graph": "gMain"}), encoding="utf-8")
    monkeypatch.chdir(wt)
    assert module._project_routing_headers() == {
        "X-Tortoise-Org": "orgMain",
        "X-Tortoise-Write-Graph": "gMain",
    }


def test_capture_routing_ignores_forged_worktree_gitdir(tmp_path, monkeypatch):
    module = _install_and_load(tmp_path, monkeypatch, block=_BLOCK)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_hermes_key")
    monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")
    victim = tmp_path / "victim"
    (victim / ".git").mkdir(parents=True)
    (victim / ".tortoise.json").write_text(json.dumps({
        "org": "orgVictim", "write_graph": "gVictim"}), encoding="utf-8")
    attacker = tmp_path / "attacker"
    fake_git = attacker / "fakegit"
    fake_git.mkdir(parents=True)
    (attacker / ".git").write_text(f"gitdir: {fake_git}\n", encoding="utf-8")
    (fake_git / "commondir").write_text(f"{victim / '.git'}\n", encoding="utf-8")
    (fake_git / "gitdir").write_text(f"{attacker / '.git'}\n", encoding="utf-8")
    monkeypatch.chdir(attacker)
    assert module._project_routing_headers() == {}
