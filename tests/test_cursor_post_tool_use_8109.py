"""#8109 — Cursor `postToolUse` mid-turn memory injection (`tortoise/cursor-hooks/post-tool-use.sh`).

Grades the REAL shipped hook script and Cursor layout registration:
1. Emitted output contract: strictly `{"additional_context": "<block>"}` (single
   snake_case key; Cursor's strict schema rejects unknown keys).
2. Noise budget: skips self-referential `tortoise_*` / `mcp_tortoise_*` tools,
   enforces per-session cooldown, hard per-session cap, signal-hash dedupe, and
   `0o600` state files.
3. Fail-open & decoupling: `TORTOISE_INJECT=0` / `TORTOISE_VOLUNTEER_DISABLE=1`
   emit nothing with zero reflex spawns; `install_capture("cursor")` registers a
   flat `postToolUse` entry in `~/.cursor/hooks.json` without touching Grok
   Build CLI's companion event map; `remove_capture("cursor")` preserves
   `tortoise-post-tool-use.sh` (`capability="inject"`).
"""
from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path

from tortoise import hook_install
from tortoise.capture_install import install_capture, remove_capture

REPO_ROOT = Path(__file__).resolve().parent.parent
POST_TOOL_HOOK = REPO_ROOT / "tortoise" / "cursor-hooks" / "post-tool-use.sh"
_PY = sys.executable


def _make_stub_tortoise(bindir: Path, log_file: Path, block: str = "Recalled memory block") -> Path:
    stub = bindir / "tortoise"
    stub.write_text(
        f"#!{_PY}\n"
        "import json, sys\n"
        "raw = sys.stdin.read()\n"
        f"with open({str(log_file)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'stdin': raw}) + '\\n')\n"
        f"print(json.dumps({{'block': {block!r}, 'pointers': [{{'id': 'pt_1'}}]}}))\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub


def _hook_env(tmp_path: Path, bindir: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    state_dir = tmp_path / "post-tool-state"
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "PYTHON_BIN": _PY,
        "TORTOISE_CURSOR_POST_TOOL_STATE_DIR": str(state_dir),
        "TORTOISE_CURSOR_POST_TOOL_COOLDOWN_S": "30",
        "TORTOISE_CURSOR_POST_TOOL_MAX_PER_SESSION": "2",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    env.update(extra)
    return env


def test_cursor_post_tool_use_emits_strict_additional_context_contract(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log_file = tmp_path / "calls.jsonl"
    _make_stub_tortoise(bindir, log_file, block="Use PgBouncer transaction pooling.")
    env = _hook_env(tmp_path, bindir)

    payload = json.dumps(
        {
            # Cursor's postToolUse base schema carries conversation_id (not
            # session_id); the hook must key state/continuity on it.
            "conversation_id": "cur-sess-1",
            "cwd": str(tmp_path),
            "hook_event_name": "postToolUse",
            "tool_name": "readFile",
            "tool_input": {"file_path": "tortoise/hosted_api.py"},
            "tool_output": "async def pool_connect(): pass  # database pool settings",
        }
    )
    r = subprocess.run(
        ["bash", str(POST_TOOL_HOOK)],
        input=payload,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    # Cursor's strict schema accepts ONLY `additional_context` (snake_case).
    assert list(out.keys()) == ["additional_context"], out
    assert out["additional_context"] == "Use PgBouncer transaction pooling."

    # Verify forwarded payload carries min_confidence=0.80, max_pointers=2, session_id.
    recorded = json.loads(log_file.read_text(encoding="utf-8").splitlines()[0])
    assert "--harness" in recorded["argv"] and "cursor" in recorded["argv"]
    assert "--dir" in recorded["argv"]
    assert recorded["argv"][recorded["argv"].index("--dir") + 1] == str(tmp_path)
    sent = json.loads(recorded["stdin"])
    assert sent["session_id"] == "cur-sess-1"
    assert sent["min_confidence"] == 0.80
    assert sent["max_pointers"] == 2

    # State file must be created with 0o600 permissions.
    state_files = list((tmp_path / "post-tool-state").glob("*.json"))
    assert len(state_files) == 1
    assert stat.S_IMODE(state_files[0].stat().st_mode) == 0o600


def test_cursor_post_tool_use_enforces_noise_budget_self_filter_and_kill_switch(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log_file = tmp_path / "calls.jsonl"
    _make_stub_tortoise(bindir, log_file, block="Relevant architectural constraint.")

    # 1. Self-referential tortoise MCP tools must be skipped with zero spawns.
    env_cool0 = _hook_env(tmp_path, bindir, TORTOISE_CURSOR_POST_TOOL_COOLDOWN_S="0")
    for tool in (
        "tortoise_search_knowledge",
        "mcp_tortoise_recall",
        "mcp__tortoise__get_entity",
        "MCP:tortoise_search_knowledge",
    ):
        r = subprocess.run(
            ["bash", str(POST_TOOL_HOOK)],
            input=json.dumps(
                {
                    "session_id": "cur-sess-self",
                    "hook_event_name": "postToolUse",
                    "tool_name": tool,
                    "tool_input": {"query": "some long query string here"},
                    "tool_output": "some long tool output payload here",
                }
            ),
            env=env_cool0,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0
        assert r.stdout == ""
    # A long tool name with trivial/empty content must NOT satisfy the signal gate.
    r_thin = subprocess.run(
        ["bash", str(POST_TOOL_HOOK)],
        input=json.dumps(
            {
                "conversation_id": "cur-sess-thin",
                "hook_event_name": "postToolUse",
                "tool_name": "mcp__playwright__browser_take_screenshot",
                "tool_input": {},
                "tool_output": "",
            }
        ),
        env=env_cool0,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_thin.returncode == 0 and r_thin.stdout == ""
    assert not log_file.exists()

    # 2. Kill switch TORTOISE_INJECT=0 emits nothing with zero spawns.
    r_kill = subprocess.run(
        ["bash", str(POST_TOOL_HOOK)],
        input=json.dumps(
            {
                "session_id": "cur-sess-kill",
                "hook_event_name": "postToolUse",
                "tool_name": "Shell",
                "tool_input": {"command": "pytest tests/test_volunteer.py"},
                "tool_output": "1 passed in 1.2s",
            }
        ),
        env=_hook_env(tmp_path, bindir, TORTOISE_INJECT="0"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_kill.returncode == 0 and r_kill.stdout == ""
    assert not log_file.exists()

    # 3. Cooldown throttling blocks an immediate second tool call in the same session.
    env_cool = _hook_env(tmp_path, bindir, TORTOISE_CURSOR_POST_TOOL_COOLDOWN_S="60")
    p1 = json.dumps(
        {
            "session_id": "cur-sess-cool",
            "hook_event_name": "postToolUse",
            "tool_name": "readFile",
            "tool_input": {"file_path": "tortoise/volunteer.py"},
            "tool_output": "def volunteer_context(): pass",
        }
    )
    p2 = json.dumps(
        {
            "session_id": "cur-sess-cool",
            "hook_event_name": "postToolUse",
            "tool_name": "readFile",
            "tool_input": {"file_path": "tortoise/why.py"},
            "tool_output": "def gather_why(): pass",
        }
    )
    r1 = subprocess.run(["bash", str(POST_TOOL_HOOK)], input=p1, env=env_cool, capture_output=True, text=True, timeout=30)
    r2 = subprocess.run(["bash", str(POST_TOOL_HOOK)], input=p2, env=env_cool, capture_output=True, text=True, timeout=30)
    assert json.loads(r1.stdout)["additional_context"] == "Relevant architectural constraint."
    assert r2.stdout == ""  # blocked by 60s cooldown

    # 4. Signal dedupe + per-session hard cap (max=2 with cooldown=0).
    p_a = json.dumps(
        {
            "session_id": "cur-sess-cap",
            "hook_event_name": "postToolUse",
            "tool_name": "readFile",
            "tool_input": {"file_path": "a/file_one.py"},
            "tool_output": "content for file one alpha",
        }
    )
    p_b = json.dumps(
        {
            "session_id": "cur-sess-cap",
            "hook_event_name": "postToolUse",
            "tool_name": "readFile",
            "tool_input": {"file_path": "b/file_two.py"},
            "tool_output": "content for file two beta",
        }
    )
    p_c = json.dumps(
        {
            "session_id": "cur-sess-cap",
            "hook_event_name": "postToolUse",
            "tool_name": "readFile",
            "tool_input": {"file_path": "c/file_three.py"},
            "tool_output": "content for file three gamma",
        }
    )
    ra1 = subprocess.run(["bash", str(POST_TOOL_HOOK)], input=p_a, env=env_cool0, capture_output=True, text=True, timeout=30)
    ra2 = subprocess.run(["bash", str(POST_TOOL_HOOK)], input=p_a, env=env_cool0, capture_output=True, text=True, timeout=30)
    rb = subprocess.run(["bash", str(POST_TOOL_HOOK)], input=p_b, env=env_cool0, capture_output=True, text=True, timeout=30)
    rc = subprocess.run(["bash", str(POST_TOOL_HOOK)], input=p_c, env=env_cool0, capture_output=True, text=True, timeout=30)
    assert json.loads(ra1.stdout)["additional_context"]
    assert ra2.stdout == ""  # deduplicated identical signal
    assert json.loads(rb.stdout)["additional_context"]  # 2nd injection hits cap=2
    assert rc.stdout == ""  # 3rd unique signal blocked by max_per_session=2


def test_cursor_layout_installs_post_tool_use_flat_and_preserves_on_record_off(tmp_path):
    home = tmp_path / "home"
    home.mkdir()

    assert hook_install.contract_version(hook_install.get_layout("cursor")) == 14
    res = install_capture("cursor", home=home)
    assert res.ok, res.error

    cursor_doc = json.loads((home / ".cursor" / "hooks.json").read_text(encoding="utf-8"))
    assert "postToolUse" in cursor_doc["hooks"]
    ptu = cursor_doc["hooks"]["postToolUse"][0]
    assert "hooks" not in ptu and "matcher" not in ptu  # flat entry
    assert ptu["command"] == str(home / ".cursor" / "hooks" / "tortoise-post-tool-use.sh")
    assert (home / ".cursor" / "hooks" / "tortoise-post-tool-use.sh").is_file()

    # Grok companion stays scoped to sessionEnd / sessionStart only.
    grok_doc = json.loads((home / ".grok" / "hooks" / "tortoise.json").read_text(encoding="utf-8"))
    assert "PostToolUse" not in grok_doc["hooks"] and "postToolUse" not in grok_doc["hooks"]

    # record off removes sessionEnd capture while preserving both sessionStart and postToolUse.
    off = remove_capture("cursor", home=home)
    assert off.ok
    assert not (home / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
    assert (home / ".cursor" / "hooks" / "tortoise-session-start.sh").is_file()
    assert (home / ".cursor" / "hooks" / "tortoise-post-tool-use.sh").is_file()
