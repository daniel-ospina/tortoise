"""#17970 — compaction-survival memory refresh across Claude Code, Codex, Cursor.

Covers the continuity-epoch reset in ``tortoise/inject_continuity.py`` and the
shipped compaction hooks (install, drift, upgrade, uninstall, plugin bundles and
real stdin payload handling).  Gemini CLI ``PreCompress`` is explicitly asserted
absent because it is advisory-only and cannot inject ``additionalContext``.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from tortoise import capture_install, hook_install, inject_continuity, inject_settings
from tortoise.recall_neighborhood import MAX_INJECT_BLOCK_CHARS

REPO_ROOT = Path(__file__).resolve().parents[1]
CLAUDE_HOOKS = REPO_ROOT / "tortoise" / "claude-hooks"
CODEX_HOOKS = REPO_ROOT / "tortoise" / "codex-hooks"
CURSOR_HOOKS = REPO_ROOT / "tortoise" / "cursor-hooks"
PLUGIN_DIR = REPO_ROOT / "plugins" / "tortoise"


def _env(tmp_path: Path, *, db_path: Path | None = None, **extra: str) -> dict:
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "TORTOISE_DB_URI": "",
        "TORTOISE_IMPORT_RECEIPT_DIR": str(tmp_path / "state" / "import-receipts"),
        "TORTOISE_CAPTURE": "0",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
        "TORTOISE_DISABLE_EMBEDDINGS": "1",
        "TORTOISE_SRC_DIR": str(REPO_ROOT),
        "PYTHON_BIN": sys.executable,
        "PYTHONPATH": str(REPO_ROOT),
    }
    if db_path is not None:
        env["TORTOISE_DB_PATH"] = str(db_path)
    env.pop("TORTOISE_DB_PATH", None) if db_path is None else None
    env.update(extra)
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    return env


def _run_hook(script: Path, payload: dict | str, *, env: dict, args: list[str] | None = None,
              timeout: int = 60) -> subprocess.CompletedProcess:
    stdin = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run(
        ["bash", str(script), *(args or [])],
        input=stdin,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _seed_graph(db_path: Path, env: dict) -> None:
    seed = """
import os
from tortoise.embeddings import EmbeddingModel
from tortoise.sdk import TortoiseSDK
EmbeddingModel.get = classmethod(lambda cls, *a, **kw: None)
sdk = TortoiseSDK(db_path=os.environ["TORTOISE_DB_PATH"], _skip_embed_warmup=True)
p = sdk._create_point("statement", "Quartz billing ledger reconciles at 02:00 UTC")
sdk._get_proj().g.query(
    "MATCH (n:Point {id:$id}) SET n.confidence=0.92, n.posterior_alpha=12.0, n.posterior_beta=1.0",
    params={"id": p["id"]},
)
sdk._create_object("Quartz zero-error billing migration", "goal", status="live")
sdk._create_event(
    "Quartz decision: keep ledger reconciliation on the primary region",
    "decision", status="live", endedAt="2026-12-30T12:00:00Z",
)
sdk.close()
"""
    r = subprocess.run([sys.executable, "-c", seed], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr


# ── continuity ledger + refresh renderer ───────────────────────────────────


def test_compaction_epoch_reset_and_idempotent_double_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_IMPORT_RECEIPT_DIR", str(tmp_path / "state" / "import-receipts"))
    started = inject_continuity.record_session_start(
        "claude", "sess-c", ["object/goal_1", "event/dec_1", "point/pt_1"], now=1000.0,
    )
    assert started is not None and started.compaction_epoch == 0
    assert started.compaction_pending is False

    first = inject_continuity.record_compaction("claude", "sess-c", now=1001.0)
    assert first is not None
    assert first.compaction_epoch == 1
    assert first.compaction_pending is True
    assert first.delivered_ids == ()
    assert first.turn_index == 0
    assert first.session_start_injected is False

    # Codex fires PreCompact AND PostCompact for one compaction: one epoch bump.
    second = inject_continuity.record_compaction("claude", "sess-c", phase="post", now=1002.0)
    assert second is not None and second.compaction_epoch == 1
    assert second.compaction_pending is True

    loaded = inject_continuity.load_ledger("claude", "sess-c", now=1003.0)
    assert loaded is not None and loaded.compaction_epoch == 1
    assert 'compaction_epoch' in inject_continuity.ledger_path("claude", "sess-c").read_text()

    kept = inject_continuity.record_turn(
        "claude", "sess-c", [], turn_index=1,
        clear_compaction_pending=False, now=1003.5,
    )
    assert kept is not None and kept.compaction_pending is True

    consumed = inject_continuity.record_turn(
        "claude", "sess-c", ["object/goal_1"], turn_index=1, now=1004.0,
    )
    assert consumed is not None
    assert consumed.compaction_pending is False
    assert consumed.compaction_epoch == 1
    # PostCompact AFTER the refresh was delivered for this epoch must not reset
    # or clear the delivered IDs again.
    late_post = inject_continuity.record_compaction(
        "claude", "sess-c", phase="post", now=1004.5)
    assert late_post is not None
    assert late_post.compaction_epoch == 1
    assert late_post.compaction_pending is False
    assert late_post.delivered_ids == ("object/goal_1",)
    # A LATER compaction starts a new epoch.
    third = inject_continuity.record_compaction("claude", "sess-c", now=1005.0)
    assert third is not None and third.compaction_epoch == 2
    # A standalone PostCompact on a fresh session still begins a cycle.
    fresh_post = inject_continuity.record_compaction(
        "claude", "sess-fresh-post", phase="post", now=1006.0)
    assert fresh_post is not None
    assert fresh_post.compaction_epoch == 1
    assert fresh_post.compaction_pending is True


def test_render_compaction_refresh_is_bounded_and_has_explicit_elision_notice():
    data = {
        "active_goals": [
            {"id": f"g{i}", "objectKind": "goal", "name": f"Long strategic goal {i} " + "detail " * 20}
            for i in range(7)
        ],
        "recent_decisions": [
            {"id": f"d{i}", "eventKind": "decision", "name": f"Recorded decision {i} " + "detail " * 20}
            for i in range(7)
        ],
    }
    block, refs = inject_continuity.render_compaction_refresh(data, source_label="local")
    assert "# Tortoise memory refresh (post-compaction)" in block
    assert "object/g0" in block and "event/d0" in block
    assert len(block) <= MAX_INJECT_BLOCK_CHARS
    assert all(ref in block for ref in refs)
    assert "omitted" in block and "truncated" in block, (
        "a budget-dropped refresh item must leave an explicit elision notice")

    small, small_refs = inject_continuity.render_compaction_refresh(
        {"active_goals": data["active_goals"][:1]}, max_tokens=450,
    )
    assert small and small_refs == ["object/g0"]
    assert "omitted" not in small, "no elision notice when every item fit"

    # A ref-less item is still an item: it must render (and count if dropped),
    # never be mistaken for a section heading and silently disappear.
    refless, refless_refs = inject_continuity.render_compaction_refresh({
        "active_goals": [{"id": "g1", "name": "Goal one"}],
        "recent_decisions": [{"id": "", "eventKind": "decision", "name": "Decision without id"}],
    })
    assert "Goal one" in refless and "Decision without id" in refless
    assert refless_refs == ["object/g1"]
    assert "omitted" not in refless

    # Older-server recent_events fallback counts every candidate before capping.
    fallback, fallback_refs = inject_continuity.render_compaction_refresh({
        "recent_events": [
            {"id": f"d{i}", "eventKind": "decision", "name": f"Decision fallback {i}"}
            for i in range(9)
        ],
    })
    assert len(fallback_refs) == 5
    assert "omitted" in fallback and "4 more items" in fallback


# ── install / drift / upgrade / uninstall + plugin bundles ─────────────────


def test_layouts_and_plugin_bundles_register_compaction_hooks():
    claude = hook_install.get_layout("claude")
    pre = next(s for s in claude.scripts if s.event == "PreCompact")
    assert pre.name == "pre-compact.sh"
    assert pre.source == CLAUDE_HOOKS / "pre-compact.sh"
    assert pre.timeout == 30
    post = next(s for s in claude.scripts if s.event == "PostCompact")
    assert post.name == "post-compact.sh"
    assert post.source == CLAUDE_HOOKS / "post-compact.sh"
    assert post.timeout == 30
    assert post.command_args == ("post",)

    codex = hook_install.get_layout("codex")
    pre_c = next(s for s in codex.scripts if s.event == "PreCompact")
    post_c = next(s for s in codex.scripts if s.event == "PostCompact")
    assert (pre_c.name, post_c.name) == (
        "tortoise-pre-compact.sh", "tortoise-post-compact.sh")
    assert pre_c.source == post_c.source == CODEX_HOOKS / "compact.sh"
    assert pre_c.command_args == ("pre",) and post_c.command_args == ("post",)

    cursor = hook_install.get_layout("cursor")
    pre_cur = next(s for s in cursor.scripts if s.event == "preCompact")
    assert pre_cur.name == "tortoise-pre-compact.sh"
    assert pre_cur.source == CURSOR_HOOKS / "pre-compact.sh"

    # Gemini CLI PreCompress is advisory-only (no additionalContext, no
    # SessionStart source=compact) and must remain excluded from installed
    # layouts/events.
    assert hook_install.get_layout_optional("gemini") is None
    assert "gemini" not in hook_install.HARNESS_LAYOUTS
    all_events = {
        spec.event for layout in hook_install.HARNESS_LAYOUTS.values()
        for spec in layout.scripts
    }
    assert "PreCompress" not in all_events and "preCompress" not in all_events

    # Claude plugin bundle: byte-identical script + PreCompact registration.
    claude_hooks = json.loads((PLUGIN_DIR / "hooks" / "hooks.json").read_text())
    assert {"PreCompact", "PostCompact"} <= set(claude_hooks["hooks"])
    cmd = claude_hooks["hooks"]["PreCompact"][0]["hooks"][0]["command"]
    assert cmd == '"${CLAUDE_PLUGIN_ROOT}/scripts/pre-compact.sh"'
    post_cmd = claude_hooks["hooks"]["PostCompact"][0]["hooks"][0]["command"]
    assert post_cmd == '"${CLAUDE_PLUGIN_ROOT}/scripts/post-compact.sh" post'
    for script_name in ("pre-compact.sh", "post-compact.sh"):
        bundled = PLUGIN_DIR / "scripts" / script_name
        assert bundled.read_bytes() == (CLAUDE_HOOKS / script_name).read_bytes()
        assert bundled.stat().st_mode & 0o100

    # Codex plugin bundle: own hooks file (not the Claude seam) + script parity.
    manifest = json.loads((PLUGIN_DIR / ".codex-plugin" / "plugin.json").read_text())
    assert manifest["hooks"] == "./.codex-plugin/hooks.json"
    codex_hooks = json.loads((PLUGIN_DIR / ".codex-plugin" / "hooks.json").read_text())
    assert set(codex_hooks["hooks"]) == {"PreCompact", "PostCompact"}
    bundled_codex = PLUGIN_DIR / ".codex-plugin" / "scripts" / "compact.sh"
    assert bundled_codex.read_bytes() == (CODEX_HOOKS / "compact.sh").read_bytes()
    for event, phase in (("PreCompact", "pre"), ("PostCompact", "post")):
        command = codex_hooks["hooks"][event][0]["hooks"][0]["command"]
        assert "${PLUGIN_ROOT}/.codex-plugin/scripts/compact.sh" in command
        assert command.endswith(phase)


def test_install_detect_upgrade_and_uninstall_compaction_hooks(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("GROK_HOME", raising=False)

    # Claude: fresh install registers PreCompact; a stale PreCompact script is
    # detected + repaired by upgrade; full uninstall removes it cleanly.
    proj = tmp_path / "proj"
    proj.mkdir()
    assert capture_install.install_capture("claude", root=proj, home=home).ok
    settings = json.loads((proj / ".claude" / "settings.json").read_text())
    assert {"PreCompact", "PostCompact"} <= set(settings["hooks"])
    assert (proj / ".claude" / "hooks" / "pre-compact.sh").is_file()
    assert (proj / ".claude" / "hooks" / "post-compact.sh").is_file()
    assert hook_install.detect_install(proj, "claude") == []
    stale = proj / ".claude" / "hooks" / "pre-compact.sh"
    stale.write_text(stale.read_text().replace("# tortoise-hook-version: 19", "# tortoise-hook-version: 18"))
    assert any(f.kind == "stale-script" and f.script == "pre-compact.sh"
               for f in hook_install.detect_install(proj, "claude"))
    assert hook_install.upgrade_install(proj, "claude", home=home).ok
    assert hook_install.detect_install(proj, "claude") == []
    removed = capture_install.remove_capture("claude", root=proj, home=home, include_inject=True)
    assert removed.ok
    assert not (proj / ".claude" / "hooks" / "pre-compact.sh").exists()
    assert not (proj / ".claude" / "hooks" / "post-compact.sh").exists()
    assert not ({"PreCompact", "PostCompact"} & set(
        json.loads((proj / ".claude" / "settings.json").read_text()).get("hooks", {})))

    # Codex: PreCompact + PostCompact installed, drift detected, upgrade repairs,
    # full uninstall clears both scripts and registrations.
    assert capture_install.install_capture("codex", home=home).ok
    codex_root = home / ".codex"
    doc = json.loads((codex_root / "hooks.json").read_text())
    assert {"PreCompact", "PostCompact"} <= set(doc["hooks"])
    assert hook_install.detect_install(codex_root, "codex") == []
    pre_c = codex_root / "hooks" / "tortoise-pre-compact.sh"
    pre_c.unlink()
    assert any(f.kind == "missing-script" and f.script == "tortoise-pre-compact.sh"
               for f in hook_install.detect_install(codex_root, "codex"))
    assert hook_install.upgrade_install(codex_root, "codex", home=home).ok
    assert hook_install.detect_install(codex_root, "codex") == []
    assert capture_install.remove_capture("codex", home=home, include_inject=True).ok
    assert not (codex_root / "hooks" / "tortoise-pre-compact.sh").exists()
    assert not (codex_root / "hooks" / "tortoise-post-compact.sh").exists()

    # Cursor: flat preCompact entry installed, drift repaired, full uninstall clears.
    assert capture_install.install_capture("cursor", home=home).ok
    cursor_root = home / ".cursor"
    cdoc = json.loads((cursor_root / "hooks.json").read_text())
    assert "preCompact" in cdoc["hooks"]
    assert hook_install.detect_install(cursor_root, "cursor", home=home) == []
    assert (cursor_root / "hooks" / "tortoise-pre-compact.sh").is_file()
    assert capture_install.remove_capture("cursor", home=home, include_inject=True).ok
    assert not (cursor_root / "hooks" / "tortoise-pre-compact.sh").exists()
    assert "preCompact" not in json.loads((cursor_root / "hooks.json").read_text()).get("hooks", {})


# ── real hook payload handling ─────────────────────────────────────────────


def test_claude_precompact_and_sessionstart_compact_refresh(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    db_path = tmp_path / "claude_compact.db"
    env = _env(tmp_path, db_path=db_path)
    _seed_graph(db_path, env)

    start = CLAUDE_HOOKS / "session-start.sh"
    pre = CLAUDE_HOOKS / "pre-compact.sh"
    # A normal startup records the continuity ledger.
    r = _run_hook(start, {"session_id": "claude-c1", "source": "startup"}, env=env)
    assert r.returncode == 0, r.stderr
    assert "Quartz" in r.stdout
    ledger_file = Path(env["TORTOISE_IMPORT_RECEIPT_DIR"]).parent / "inject-sessions"
    assert list(ledger_file.glob("*.json"))

    # PreCompact resets the ledger epoch; stdout is EMPTY (PreCompact stdout is
    # instructions for the compaction summary, not an injection channel).
    r = _run_hook(pre, {"session_id": "claude-c1", "hook_event_name": "PreCompact", "trigger": "auto"}, env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""
    r = _run_hook(start, {"session_id": "claude-c1", "source": "compact"}, env=env)
    assert r.returncode == 0, r.stderr
    assert "# Tortoise memory refresh (post-compaction)" in r.stdout
    assert "Quartz zero-error billing migration" in r.stdout
    assert "Quartz decision" in r.stdout
    assert len(r.stdout) <= MAX_INJECT_BLOCK_CHARS + 2

    # The refresh was recorded: a normal volunteer turn must not re-inject the
    # same goals/decisions (no endless duplication).
    vol = CLAUDE_HOOKS / "volunteer-turn.sh"
    r = _run_hook(vol, {"session_id": "claude-c1", "prompt": "What did we decide about Quartz billing?"}, env=env, args=["claude"])
    assert r.returncode == 0, r.stderr
    assert "Quartz zero-error billing migration" not in r.stdout

    # PostCompact alone resets on a fresh session (idempotent if PreCompact ran)
    # and its post-compaction turn refreshes critical goals/decisions.
    post = CLAUDE_HOOKS / "post-compact.sh"
    r = _run_hook(post, {"session_id": "claude-post", "hook_event_name": "PostCompact", "trigger": "auto"}, env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""
    r = _run_hook(vol, {"session_id": "claude-post", "prompt": "Continue"}, env=env, args=["claude"])
    assert r.returncode == 0, r.stderr
    assert "# Tortoise memory refresh (post-compaction)" in r.stdout

    # SessionStart source=compact also resets the epoch itself when PreCompact
    # did not fire (both hooks are independent safety nets).
    r = _run_hook(start, {"session_id": "claude-no-pre", "source": "compact"}, env=env)
    assert r.returncode == 0, r.stderr
    assert "# Tortoise memory refresh (post-compaction)" in r.stdout

    # A payload with a session_id literally `compact` and NO source must stay
    # a normal startup digest (tab-delimited parser, no field bleed).
    r = _run_hook(start, {"session_id": "compact"}, env=env)
    assert r.returncode == 0, r.stderr
    assert "# Tortoise memory refresh (post-compaction)" not in r.stdout
    assert "# Tortoise memory (from previous sessions)" in r.stdout


def test_codex_precompact_postcompact_triggers_one_shot_refresh(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    db_path = tmp_path / "codex_compact.db"
    env = _env(tmp_path, db_path=db_path)
    _seed_graph(db_path, env)

    compact = CODEX_HOOKS / "compact.sh"
    vol = CODEX_HOOKS / "volunteer-turn.sh"
    # Turn 1 establishes a continuity ledger.
    r = _run_hook(vol, {"session_id": "codex-c1", "prompt": "Quartz billing ledger reconciliation"}, env=env, args=["codex"])
    assert r.returncode == 0, r.stderr

    for script_args, payload in (
        (["pre"], {"session_id": "codex-c1", "hook_event_name": "PreCompact", "trigger": "manual"}),
        (["post"], {"session_id": "codex-c1", "hook_event_name": "PostCompact", "trigger": "manual"}),
    ):
        r = _run_hook(compact, payload, env=env, args=script_args)
        assert r.returncode == 0, r.stderr
        assert r.stdout == ""

    # First post-compaction turn performs the bounded goals/decisions refresh.
    r1 = _run_hook(vol, {"session_id": "codex-c1", "prompt": "Continue"}, env=env, args=["codex"])
    assert r1.returncode == 0, r1.stderr
    assert "Quartz zero-error billing migration" in r1.stdout
    assert "Quartz decision" in r1.stdout
    assert "Tortoise memory refresh (post-compaction)" in r1.stdout

    # Second turn: one-shot consumed; no refresh re-injection.
    r2 = _run_hook(vol, {"session_id": "codex-c1", "prompt": "Continue"}, env=env, args=["codex"])
    assert r2.returncode == 0, r2.stderr
    assert "Quartz zero-error billing migration" not in r2.stdout


def test_cursor_precompact_resets_budget_and_next_post_tool_use_refreshes(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    db_path = tmp_path / "cursor_compact.db"
    state_dir = tmp_path / "cursor-ptu-state"
    env = _env(
        tmp_path,
        db_path=db_path,
        TORTOISE_CURSOR_POST_TOOL_STATE_DIR=str(state_dir),
        TORTOISE_CURSOR_POST_TOOL_COOLDOWN_S="0",
        TORTOISE_CURSOR_POST_TOOL_MAX_PER_SESSION="1",
    )
    _seed_graph(db_path, env)

    pre = CURSOR_HOOKS / "pre-compact.sh"
    post = CURSOR_HOOKS / "post-tool-use.sh"
    payload = {
        "conversation_id": "cursor-c1",
        "cwd": str(tmp_path),
        "hook_event_name": "preCompact",
        "trigger": "auto",
        "context_usage_percent": 86,
        "context_tokens": 110000,
        "context_window_size": 128000,
        "message_count": 40,
        "messages_to_compact": 25,
        "is_first_compaction": True,
    }
    # Exhaust the Cursor per-session noise cap + continuity ledger first.
    r = _run_hook(post, {
        "conversation_id": "cursor-c1",
        "cwd": str(tmp_path),
        "hook_event_name": "postToolUse",
        "tool_name": "readFile",
        "tool_input": {"file_path": str(tmp_path / "billing.py")},
        "tool_output": "def reconcile_ledger(): return 'Quartz billing'  # long enough tool output signal",
    }, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    # preCompact: observational only, empty stdout, exits 0.
    r = _run_hook(pre, payload, env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""

    # postToolUse after compaction must inject the bounded refresh (cap reset).
    r = _run_hook(post, {
        "conversation_id": "cursor-c1",
        "cwd": str(tmp_path),
        "hook_event_name": "postToolUse",
        "tool_name": "readFile",
        "tool_input": {"file_path": str(tmp_path / "billing.py")},
        "tool_output": "def reconcile_ledger(): return 'Quartz billing'  # long enough tool output signal",
    }, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout) if r.stdout.strip() else {}
    assert set(out) == {"additional_context"}, out
    assert "Tortoise memory refresh (post-compaction)" in out["additional_context"]
    assert "Quartz zero-error billing migration" in out["additional_context"]

    # Even under inject.mode=session-start (per-turn injection off), the
    # one-shot post-compaction refresh still fires on the next postToolUse
    # instead of being silently dropped by the early return.
    inject_settings.set_inject_settings(
        harness="cursor", mode="session-start",
        settings_path=home / ".tortoise" / "settings.json",
    )
    r = _run_hook(pre, {**payload, "conversation_id": "cursor-c2"}, env=env)
    assert r.returncode == 0, r.stderr
    r = _run_hook(post, {
        "conversation_id": "cursor-c2",
        "cwd": str(tmp_path),
        "hook_event_name": "postToolUse",
        "tool_name": "readFile",
        "tool_input": {"file_path": str(tmp_path / "billing.py")},
        "tool_output": "def reconcile_ledger(): return 'Quartz billing'  # long enough tool output signal",
    }, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    out2 = json.loads(r.stdout) if r.stdout.strip() else {}
    assert "Tortoise memory refresh (post-compaction)" in out2.get("additional_context", "")


def test_context_fetch_failure_still_resets_compaction_epoch(tmp_path, monkeypatch):
    """SessionStart source=compact is the independent reset safety net: a
    failed context fetch must still bump the epoch and leave pending=True so
    the next successful turn retries the refresh."""
    import urllib.error
    import urllib.request
    from types import SimpleNamespace

    from tortoise import __main__ as main_mod

    receipt = tmp_path / "state" / "import-receipts"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TORTOISE_IMPORT_RECEIPT_DIR", str(receipt))
    monkeypatch.delenv("TORTOISE_INJECT", raising=False)
    monkeypatch.delenv("TORTOISE_VOLUNTEER_DISABLE", raising=False)

    inject_continuity.record_session_start("claude", "ctx-fail", ["object/goal_1"])
    monkeypatch.setattr(
        main_mod, "_resolve_config_path",
        lambda **kw: (None, {}, "tt_fake", "https://api.premiselabs.co"),
    )

    def _boom(req, timeout=None):
        raise urllib.error.URLError("context store offline")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    args = SimpleNamespace(
        db=None, session_id="ctx-fail", harness="claude", json=False,
        days=7, auto=True, dir=str(tmp_path), compaction_refresh=True,
    )
    assert main_mod._cmd_context(args) == 1
    ledger = inject_continuity.load_ledger("claude", "ctx-fail")
    assert ledger is not None
    assert ledger.compaction_epoch == 1
    assert ledger.compaction_pending is True
    assert ledger.delivered_ids == ()


def test_new_compaction_hooks_fail_open_offline_unconfigured(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "TORTOISE_SRC_DIR": str(tmp_path / "no-checkout"),
        "TORTOISE_IMPORT_RECEIPT_DIR": str(tmp_path / "state" / "import-receipts"),
        "TMPDIR": str(home),
    }
    cases = [
        ("claude", CLAUDE_HOOKS / "pre-compact.sh", [], {"session_id": "s"}),
        ("claude", CLAUDE_HOOKS / "post-compact.sh", ["post"],
         {"session_id": "s", "hook_event_name": "PostCompact"}),
        ("codex", CODEX_HOOKS / "compact.sh", ["pre"], {"session_id": "s", "hook_event_name": "PreCompact"}),
        ("codex", CODEX_HOOKS / "compact.sh", ["post"], {"session_id": "s", "hook_event_name": "PostCompact"}),
        ("cursor", CURSOR_HOOKS / "pre-compact.sh", [], {"conversation_id": "c", "hook_event_name": "preCompact"}),
    ]
    for idx, (harness, script, args, payload) in enumerate(cases):
        # Install each hook in its own isolated tree so BASH_SOURCE/../.. cannot
        # reach the repo checkout's .venv (genuinely unresolved) and each case
        # gets its own fresh breadcrumb path check.
        isolated = tmp_path / "isolated" / f"{idx}-{harness}" / script.name
        isolated.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(script, isolated)
        os.chmod(isolated, 0o755)
        crumb = (Path(env["TORTOISE_IMPORT_RECEIPT_DIR"]).parent
                 / "capture-errors" / f"{harness}-install.json")
        crumb.unlink(missing_ok=True)
        r = _run_hook(isolated, payload, env=env, args=args)
        assert r.returncode == 0, (script, r.stderr)
        assert r.stdout == "", (script, r.stdout)
        assert crumb.is_file(), (script, "unresolved compaction hook left no breadcrumb")
        assert json.loads(crumb.read_text())["kind"] == "install-inert"
        # Garbage / empty stdin is also a fail-open no-op.
        crumb.unlink(missing_ok=True)
        r = _run_hook(isolated, "not json", env=env, args=args)
        assert r.returncode == 0, (script, r.stderr)
        assert r.stdout == "", (script, r.stdout)


def test_failed_context_fetch_preserves_compaction_pending(tmp_path, monkeypatch):
    """A transient session-context fetch failure must not consume the one-shot
    post-compaction refresh (record_turn's clear flag stays False)."""
    import io
    import urllib.error
    import urllib.request
    from types import SimpleNamespace

    from tortoise import __main__ as main_mod

    receipt = tmp_path / "state" / "import-receipts"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TORTOISE_IMPORT_RECEIPT_DIR", str(receipt))
    monkeypatch.delenv("TORTOISE_INJECT", raising=False)
    monkeypatch.delenv("TORTOISE_VOLUNTEER_DISABLE", raising=False)

    inject_continuity.record_session_start("codex", "sess-fail", ["point/p1"])
    inject_continuity.record_compaction("codex", "sess-fail")

    seen_post = []

    class _Resp:
        def __init__(self, body):
            self._body = body

        def read(self):
            return json.dumps(self._body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        if req.get_method() == "GET":
            raise urllib.error.URLError("session context offline")
        seen_post.append(json.loads(req.data))
        return _Resp({"block": "per-turn fallback", "pointers": [], "why": [], "surfaced": []})

    monkeypatch.setattr(
        main_mod, "_resolve_config_path",
        lambda **kw: (None, {}, "tt_fake", "https://api.premiselabs.co"),
    )
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps([
        {"role": "user", "content": "Check billing ledger state"},
    ])))
    args = SimpleNamespace(
        file=None, session_id="sess-fail", prior_context=None,
        min_confidence=None, max_pointers=None, no_why=True, json=True,
        auto=True, harness="codex", dir=str(tmp_path),
    )
    assert main_mod._cmd_volunteer(args) == 0
    assert len(seen_post) == 1
    ledger = inject_continuity.load_ledger("codex", "sess-fail")
    assert ledger is not None and ledger.compaction_pending is True, (
        "a failed context fetch silently consumed the post-compaction refresh")
