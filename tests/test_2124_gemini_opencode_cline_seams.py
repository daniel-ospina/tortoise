"""End-to-end verification of two-way Gemini CLI, OpenCode V2, and Cline seams (#2124).

Grades the REAL shipped artifacts (not mocks):
1. Gemini CLI: `tortoise install gemini` (.gemini/settings.json hooks.BeforeAgent,
   timeout in milliseconds, merge/idempotency/repair/uninstall/symlink-escape),
   `volunteer-turn.sh gemini` against a seeded embedded graph (strict JSON with
   hookEventName="BeforeAgent", additionalContext, marker systemMessage), and
   `parse_gemini` (JSONL with $patch/$rewindTo/$set + legacy JSON snapshot).
2. OpenCode V2: `tortoise install opencode` (.opencode/plugins/tortoise/,
   ownership, symlink-escape, dry-run, uninstall), live Node execution of the
   INSTALLED V2 plugin against the seeded embedded graph (Turn 1 injection +
   same-turn tool-loop cache + Turn 2 prior_context suppression), wheel
   packaging pin in pyproject.toml, and `parse_opencode` (V2 SQLite, V1 SQLite,
   ::session-id selector, WAL-safe zero-write check).
3. Cline: `parse_cline` (api_conversation_history.json + <environment_details>
   stripping) and `sessions import --harness` exposure for all three harnesses.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tortoise import inject_settings
from tortoise.session_import import (
    PARSERS,
    opencode_selected_session_id,
    parse_cline,
    parse_gemini,
    parse_opencode,
    parse_transcript,
)

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOK = _REPO_ROOT / "tortoise" / "claude-hooks" / "volunteer-turn.sh"
_PY = sys.executable

_SEED = """
import os
from tortoise.sdk import TortoiseSDK
sdk = TortoiseSDK(db_path=os.environ["TORTOISE_DB_PATH"])
proj = sdk._get_proj()
ev = sdk._create_point(
    "evidence",
    "CI deploys on main merge via GitHub Actions [supporting record]")
claim = sdk._create_point(
    "statement",
    "The CI pipeline deploys via GitHub Actions on main merge.")
sdk._create_operator("IMPL", ev["id"], [claim["id"]])
for pid, a, b in ((claim["id"], 12.0, 1.0), (ev["id"], 12.0, 1.0)):
    m = round(a / (a + b), 4)
    proj.g.query(
        "MATCH (n:Point {id:$id}) SET n.confidence=$c, "
        "n.posterior_alpha=$a, n.posterior_beta=$b",
        params={"id": pid, "a": a, "b": b, "c": m})
sdk.close()
"""

_RE_MENTION = "So CI deploys via GitHub Actions on main merge."


@pytest.fixture
def seeded_env(tmp_path):
    db = tmp_path / "seams.db"
    home = tmp_path / "home"
    home.mkdir()
    base = {
        **os.environ,
        "TORTOISE_DB_PATH": str(db),
        "TORTOISE_DB_URI": "",
        "HOME": str(home),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
        "TORTOISE_SRC_DIR": str(_REPO_ROOT),
        "PYTHON_BIN": _PY,
    }
    subprocess.run(
        [_PY, "-c", _SEED], env=base, check=True, capture_output=True, timeout=120
    )
    return base


def _run(argv, env, stdin: str | None = None, cwd: str | None = None):
    return subprocess.run(
        [_PY, "-m", "tortoise", *argv],
        input=stdin,
        env=env,
        cwd=cwd or str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )


# ── 1. Gemini CLI seam ────────────────────────────────────────────────────


def test_install_gemini_writes_before_agent_merges_and_uninstalls(tmp_path):
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    proj = tmp_path / "proj"
    proj.mkdir()

    # Dry-run writes nothing.
    dry = _run(["install", "gemini", "--dir", str(proj), "--dry-run"], env)
    assert dry.returncode == 0, dry.stderr
    target = proj / ".gemini" / "settings.json"
    assert not target.exists()
    assert "BeforeAgent" in dry.stdout

    # Seed pre-existing foreign hook + unrelated settings.
    target.parent.mkdir(parents=True)
    target.write_text(
        json.dumps(
            {
                "theme": "Default",
                "hooks": {
                    "BeforeTool": [
                        {
                            "matcher": "read_.*",
                            "hooks": [{"type": "command", "command": "audit.sh"}],
                        }
                    ],
                    "BeforeAgent": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": "custom-before.sh"}],
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    r1 = _run(["install", "gemini", "--dir", str(proj)], env)
    assert r1.returncode == 0, r1.stderr
    cfg = json.loads(target.read_text(encoding="utf-8"))
    assert cfg["theme"] == "Default"
    assert len(cfg["hooks"]["BeforeTool"]) == 1
    before_agent = cfg["hooks"]["BeforeAgent"]
    assert len(before_agent) == 2
    ours = before_agent[1]
    assert ours["matcher"] == "*"
    h = ours["hooks"][0]
    assert h["type"] == "command"
    assert h["command"].endswith("volunteer-turn.sh gemini")
    assert h["timeout"] == 5000  # milliseconds per Gemini CLI docs

    # Idempotent reinstall does not duplicate.
    r2 = _run(["install", "gemini", "--dir", str(proj)], env)
    assert r2.returncode == 0, r2.stderr
    cfg2 = json.loads(target.read_text(encoding="utf-8"))
    assert len(cfg2["hooks"]["BeforeAgent"]) == 2

    # Stale relocated path is repaired in place.
    cfg2["hooks"]["BeforeAgent"][1]["hooks"][0]["command"] = (
        "/nonexistent/old/volunteer-turn.sh gemini"
    )
    target.write_text(json.dumps(cfg2), encoding="utf-8")
    r_heal = _run(["install", "gemini", "--dir", str(proj)], env)
    assert r_heal.returncode == 0, r_heal.stderr
    healed = json.loads(target.read_text(encoding="utf-8"))
    assert healed["hooks"]["BeforeAgent"][1]["hooks"][0]["command"] == h["command"]

    # Uninstall removes ONLY our entry, leaving foreign BeforeAgent + BeforeTool intact.
    r_un = _run(["install", "gemini", "--dir", str(proj), "--uninstall"], env)
    assert r_un.returncode == 0, r_un.stderr
    after = json.loads(target.read_text(encoding="utf-8"))
    assert len(after["hooks"]["BeforeAgent"]) == 1
    assert after["hooks"]["BeforeAgent"][0]["hooks"][0]["command"] == "custom-before.sh"
    assert len(after["hooks"]["BeforeTool"]) == 1


@pytest.mark.parametrize(
    ("harness", "component"),
    [("gemini", ".gemini"), ("opencode", ".opencode"), ("opencode", ".opencode/plugins")],
)
def test_install_refuses_blocked_directory(tmp_path, harness, component):
    blocker = tmp_path / component
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("keep me", encoding="utf-8")
    env = {**os.environ, "HOME": str(tmp_path / "home")}
    for flags in (["--dry-run"], []):
        result = _run(["install", harness, "--dir", str(tmp_path), *flags], env)
        assert result.returncode == 1
        assert f"{blocker} is not a directory" in result.stderr
        assert "Move the file aside" in result.stderr
        assert blocker.read_text(encoding="utf-8") == "keep me"


def test_install_gemini_refuses_symlink_escape(tmp_path):
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    outside = tmp_path / "outside"
    outside.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".gemini").symlink_to(outside)

    r = _run(["install", "gemini", "--dir", str(proj)], env)
    assert r.returncode == 1
    assert "outside the install dir" in r.stderr
    assert not (outside / "settings.json").exists()


def test_volunteer_turn_hook_gemini_before_agent_contract(seeded_env):
    payload = json.dumps(
        {
            "session_id": "gem-sess-1",
            "transcript_path": "/tmp/session.jsonl",
            "cwd": "/tmp",
            "hook_event_name": "BeforeAgent",
            "prompt": "How is CI deploy triggered?",
        }
    )
    r = subprocess.run(
        ["bash", str(_HOOK), "gemini"],
        input=payload,
        env=seeded_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "BeforeAgent"
    assert "CI pipeline deploys" in hso["additionalContext"]
    assert "systemMessage" not in out  # silent by default

    # Marker visibility emits top-level systemMessage for Gemini CLI terminal display.
    # Use a fresh session_id so cross-turn continuity does not suppress the repeat turn.
    settings_path = Path(seeded_env["HOME"]) / ".tortoise" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps({"inject": {"visibility": "marker"}}), encoding="utf-8"
    )
    payload_marker = json.dumps(
        {
            "session_id": "gem-sess-2",
            "transcript_path": "/tmp/session.jsonl",
            "cwd": "/tmp",
            "hook_event_name": "BeforeAgent",
            "prompt": "How is CI deploy triggered?",
        }
    )
    r_mark = subprocess.run(
        ["bash", str(_HOOK), "gemini"],
        input=payload_marker,
        env=seeded_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r_mark.returncode == 0, r_mark.stderr
    out_mark = json.loads(r_mark.stdout)
    assert out_mark["hookSpecificOutput"]["hookEventName"] == "BeforeAgent"
    assert out_mark["systemMessage"].startswith("Tortoise recalled ")
    assert "gemini" in inject_settings.MARKER_SUPPORTED_HARNESSES
    assert inject_settings.canonical_harness("gemini-cli") == "gemini"


# ── 2. OpenCode V2 seam ───────────────────────────────────────────────────


def test_install_opencode_writes_plugin_enforces_ownership_and_uninstalls(tmp_path):
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    proj = tmp_path / "proj"
    proj.mkdir()

    # Dry-run writes nothing.
    dry = _run(["install", "opencode", "--dir", str(proj), "--dry-run"], env)
    assert dry.returncode == 0, dry.stderr
    target = proj / ".opencode" / "plugins" / "tortoise"
    assert not target.exists()
    assert "index.js" in dry.stdout

    # Install writes all three bundled files.
    r1 = _run(["install", "opencode", "--dir", str(proj)], env)
    assert r1.returncode == 0, r1.stderr
    for name in ("index.js", "package.json", "README.md"):
        assert (target / name).is_file()
    idx_text = (target / "index.js").read_text(encoding="utf-8")
    assert "tortoise-opencode-plugin" in idx_text
    assert "// tortoise-hook-version: 1" in idx_text

    # Idempotent reinstall updates cleanly.
    r2 = _run(["install", "opencode", "--dir", str(proj)], env)
    assert r2.returncode == 0, r2.stderr

    # Unrelated user file inside the plugin dir survives --uninstall.
    extra = target / "user-notes.txt"
    extra.write_text("keep me", encoding="utf-8")
    r_un = _run(["install", "opencode", "--dir", str(proj), "--uninstall"], env)
    assert r_un.returncode == 0, r_un.stderr
    assert not (target / "index.js").exists()
    assert extra.is_file()

    # Clean directory is removed on uninstall when no unrelated files remain.
    extra.unlink()
    target.rmdir()
    assert _run(["install", "opencode", "--dir", str(proj)], env).returncode == 0
    assert _run(["install", "opencode", "--dir", str(proj), "--uninstall"], env).returncode == 0
    assert not target.exists()

    # Foreign directory is refused on both install and uninstall.
    target.mkdir(parents=True)
    (target / "index.js").write_text("export default { id: 'custom' }\n", encoding="utf-8")
    r_for_in = _run(["install", "opencode", "--dir", str(proj)], env)
    assert r_for_in.returncode == 1
    assert "refusing to overwrite" in r_for_in.stderr
    r_for_un = _run(["install", "opencode", "--dir", str(proj), "--uninstall"], env)
    assert r_for_un.returncode == 1
    assert "refusing to delete" in r_for_un.stderr
    assert (target / "index.js").is_file()


def test_install_opencode_refuses_symlink_escape(tmp_path):
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    outside = tmp_path / "outside"
    outside.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".opencode").symlink_to(outside)

    r = _run(["install", "opencode", "--dir", str(proj)], env)
    assert r.returncode == 1
    assert "outside the install dir" in r.stderr
    assert not (outside / "plugins").exists()


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime required")
def test_installed_opencode_plugin_end_to_end_against_seeded_graph(seeded_env, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    inst = _run(["install", "opencode", "--dir", str(proj)], seeded_env)
    assert inst.returncode == 0, inst.stderr
    plugin_path = proj / ".opencode" / "plugins" / "tortoise" / "index.js"
    assert plugin_path.is_file()

    # Wrapper executable pointing at our test Python + repo tortoise CLI so the
    # installed JS plugin drives the REAL seeded reflex end-to-end.
    wrapper = tmp_path / "tortoise-cli"
    wrapper.write_text(
        f'#!/usr/bin/env bash\nexec "{_PY}" -m tortoise "$@"\n', encoding="utf-8"
    )
    os.chmod(wrapper, 0o755)

    driver = f"""
import plugin from {json.dumps(plugin_path.as_uri())};
const hooks = new Map();
const ctx = {{
  location: {{ directory: {json.dumps(str(proj))} }},
  options: {{ command: {json.dumps(str(wrapper))}, timeoutMs: 30000 }},
  session: {{
    async hook(name, fn) {{
      hooks.set(name, fn);
      return {{ async dispose() {{}} }};
    }},
  }},
}};
const cleanup = await plugin.setup(ctx);
await hooks.get("prompt")({{
  sessionID: "oc-e2e-1",
  messageID: "msg_1",
  prompt: {{ text: "How is CI deploy triggered?" }},
}});
const ev1 = {{ sessionID: "oc-e2e-1", system: [], messages: [] }};
await hooks.get("context")(ev1);

await hooks.get("prompt")({{
  sessionID: "oc-e2e-1",
  messageID: "msg_2",
  prompt: {{ text: {json.dumps(_RE_MENTION)} }},
}});
const ev2 = {{ sessionID: "oc-e2e-1", system: [], messages: [] }};
await hooks.get("context")(ev2);

await cleanup();
console.log(JSON.stringify({{ id: plugin.id, ev1: ev1.system, ev2: ev2.system }}));
"""
    r = subprocess.run(
        ["node", "--input-type=module", "-e", driver],
        env=seeded_env,
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr
    res = json.loads(r.stdout)
    assert res["id"] == "tortoise"
    assert len(res["ev1"]) == 1
    assert res["ev1"][0]["type"] == "text"
    assert "CI pipeline deploys" in res["ev1"][0]["text"]
    # Turn 2 re-mention must be suppressed by prior_context continuity!
    assert res["ev2"] == [], f"expected Turn 2 suppression, got {res['ev2']}"


def test_pyproject_ships_opencode_plugin_files():
    toml_text = (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for rel in (
        "opencode-plugin/index.js",
        "opencode-plugin/package.json",
        "opencode-plugin/README.md",
    ):
        assert rel in toml_text, f"{rel} missing from pyproject.toml wheel package-data"
        assert (_REPO_ROOT / "tortoise" / rel).is_file()


# ── 3. Session-store parsers (Gemini CLI, OpenCode V2/V1, Cline) ──────────


def test_parse_gemini_jsonl_replay_and_legacy_json(tmp_path):
    jsonl = tmp_path / "session-2026-12-26-abc.jsonl"
    lines = [
        json.dumps({"sessionId": "s1", "projectHash": "proj"}),
        json.dumps({"id": "m1", "type": "user", "content": "How does CI deploy?"}),
        json.dumps(
            {
                "id": "m2",
                "type": "gemini",
                "content": [
                    {"text": "thinking...", "thought": True},
                    {"text": "Draft answer"},
                ],
            }
        ),
        json.dumps({"id": "m3", "type": "info", "content": "banner ignored"}),
        json.dumps({"id": "m4", "type": "user", "content": "Mistaken turn"}),
        json.dumps({"id": "m5", "type": "gemini", "content": "Mistaken reply"}),
        json.dumps({"$rewindTo": "m4"}),
        json.dumps({"id": "m6", "type": "user", "content": "Draft question"}),
        json.dumps(
            {
                "id": "m7",
                "type": "gemini",
                "content": [
                    {"text": "hidden thought", "thought": True},
                    {"text": "main"},
                ],
            }
        ),
        json.dumps({"id": "m8", "type": "user", "content": "Remove me"}),
        # Batched history patch: updates + removeIds + orderIds (the form
        # chatRecordingService.updateMessagesFromHistory actually emits).
        json.dumps(
            {
                "$patch": {
                    "updates": [
                        {"id": "m2", "content": [{"text": "Via GitHub Actions on main."}]},
                        {"id": "m6", "content": "Which branch?"},
                    ],
                    "removeIds": ["m8"],
                    # Unlisted messages (m6) stay before the reordered suffix.
                    "orderIds": ["m7", "m1", "m2"],
                }
            }
        ),
    ]
    jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")
    turns = parse_gemini(jsonl)
    assert turns == [
        {"role": "user", "content": "Which branch?"},
        {"role": "assistant", "content": "main"},
        {"role": "user", "content": "How does CI deploy?"},
        {"role": "assistant", "content": "Via GitHub Actions on main."},
    ]

    # `$set` replaces the conversation with its messages list.
    rewritten = tmp_path / "session-set.jsonl"
    snapshot = [
        {"id": "y1", "type": "user", "content": "Reset prompt"},
        {"id": "y2", "type": "gemini", "content": "Reset reply"},
    ]
    records = [
        {"id": "x1", "type": "user", "content": "old"},
        {"$set": {"messages": snapshot}},
        {"$patch": {"id": "y2", "content": "Reset reply edited"}},
    ]
    rewritten.write_text("\n".join(map(json.dumps, records)) + "\n", encoding="utf-8")
    assert parse_gemini(rewritten) == [
        {"role": "user", "content": "Reset prompt"},
        {"role": "assistant", "content": "Reset reply edited"},
    ]

    # Legacy single-JSON ConversationRecord snapshot.
    legacy = tmp_path / "session-legacy.json"
    legacy.write_text(
        json.dumps(
            {
                "sessionId": "s-old",
                "messages": [
                    {"id": "1", "type": "user", "content": [{"text": "Legacy prompt"}]},
                    {"id": "2", "type": "gemini", "content": "Legacy reply"},
                    {"id": "3", "type": "warning", "content": "skip me"},
                ],
            }
        ),
        encoding="utf-8",
    )
    assert parse_transcript(legacy, "gemini") == [
        {"role": "user", "content": "Legacy prompt"},
        {"role": "assistant", "content": "Legacy reply"},
    ]


def test_parse_opencode_v2_v1_selector_and_wal_safety(tmp_path):
    # V2 SQLite store in WAL mode with two sessions.
    v2_dir = tmp_path / "opencode-v2"
    v2_dir.mkdir()
    db_v2 = v2_dir / "opencode.db"
    conn = sqlite3.connect(db_v2)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            type TEXT NOT NULL,
            seq INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE session_part (
            message_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            type TEXT NOT NULL,
            data TEXT NOT NULL
        );
        """
    )
    conn.execute("INSERT INTO session_v2 VALUES ('ses_old', 100, 100)")
    conn.execute("INSERT INTO session_v2 VALUES ('ses_new', 200, 300)")
    conn.execute(
        "INSERT INTO session_message VALUES ('m_old_1', 'ses_old', 'user', 1, ?)",
        (json.dumps({"text": "Old question"}),),
    )
    # Inline content after session_part rows is appended (history.ts::withParts);
    # reasoning parts must never be imported as assistant text.
    inline = [
        {"type": "reasoning", "text": "old secret"},
        {"type": "text", "text": "Inline tail"},
    ]
    conn.execute(
        "INSERT INTO session_message VALUES ('m_old_2', 'ses_old', 'assistant', 2, ?)",
        (json.dumps({"content": inline}),),
    )
    conn.execute(
        "INSERT INTO session_part VALUES ('m_old_2', 'ses_old', 0, 'text', ?)",
        (json.dumps({"type": "text", "text": "Old answer"}),),
    )
    conn.execute(
        "INSERT INTO session_message VALUES ('m_new_1', 'ses_new', 'user', 1, ?)",
        (json.dumps({"text": "New question"}),),
    )
    conn.execute(
        "INSERT INTO session_message VALUES ('m_new_2', 'ses_new', 'assistant', 2, '{}')"
    )
    conn.execute(
        "INSERT INTO session_part VALUES ('m_new_2', 'ses_new', 0, 'reasoning', ?)",
        (json.dumps({"type": "reasoning", "text": "internal thought"}),),
    )
    conn.execute(
        "INSERT INTO session_part VALUES ('m_new_2', 'ses_new', 1, 'text', ?)",
        (json.dumps({"type": "text", "text": "New answer"}),),
    )
    reasoning = {"type": "reasoning", "text": "SECRET REASONING"}
    visible = {"type": "text", "text": "visible answer"}
    conn.execute(
        "INSERT INTO session_message VALUES ('m_new_3', 'ses_new', 'assistant', 3, ?)",
        (json.dumps({"content": [reasoning, visible]}),),
    )
    conn.execute(
        "INSERT INTO session_message VALUES ('m_new_4', 'ses_new', 'assistant', 4, ?)",
        (json.dumps({"content": [reasoning]}),),
    )
    conn.commit()
    conn.close()

    # Remove -shm if present so we can verify zero sidecars are created in source dir.
    shm = Path(f"{db_v2}-shm")
    if shm.exists():
        shm.unlink()
    before_entries = sorted(p.name for p in v2_dir.iterdir())

    assert opencode_selected_session_id(v2_dir) == "ses_new"
    assert parse_opencode(v2_dir) == [
        {"role": "user", "content": "New question"},
        {"role": "assistant", "content": "New answer"},
        {"role": "assistant", "content": "visible answer"},
    ]
    assert parse_opencode(f"{db_v2}::ses_old") == [
        {"role": "user", "content": "Old question"},
        {"role": "assistant", "content": "Old answer\nInline tail"},
    ]
    assert sorted(p.name for p in v2_dir.iterdir()) == before_entries

    # V1 SQLite fallback (session / message / part).
    db_v1 = tmp_path / "opencode-v1.db"
    c1 = sqlite3.connect(db_v1)
    c1.executescript(
        """
        CREATE TABLE session (id TEXT PRIMARY KEY, time_updated INTEGER NOT NULL);
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, time_created INTEGER NOT NULL, data TEXT NOT NULL);
        CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL, time_created INTEGER NOT NULL, data TEXT NOT NULL);
        """
    )
    c1.execute("INSERT INTO session VALUES ('s1', 500)")
    c1.execute(
        "INSERT INTO message VALUES ('m1', 's1', 1, ?)",
        (json.dumps({"role": "user"}),),
    )
    c1.execute(
        "INSERT INTO part VALUES ('p1', 'm1', 's1', 1, ?)",
        (json.dumps({"type": "text", "text": "V1 prompt"}),),
    )
    c1.execute(
        "INSERT INTO message VALUES ('m2', 's1', 2, ?)",
        (json.dumps({"role": "assistant"}),),
    )
    c1.execute(
        "INSERT INTO part VALUES ('p2', 'm2', 's1', 2, ?)",
        (json.dumps({"type": "text", "text": "V1 reply"}),),
    )
    # V1 can store parts separately, inline, or both on the same message.
    c1.execute(
        "INSERT INTO part VALUES ('p3', 'm2', 's1', 3, ?)",
        (json.dumps(reasoning),),
    )
    for seq, content in enumerate(([reasoning], [reasoning, visible], inline), start=3):
        c1.execute(
            "INSERT INTO message VALUES (?, 's1', ?, ?)",
            (f"m{seq}", seq, json.dumps({"role": "assistant", "content": content})),
        )
    c1.execute(
        "INSERT INTO part VALUES ('p4', 'm5', 's1', 4, ?)",
        (json.dumps({"type": "text", "text": "Stored answer"}),),
    )
    c1.commit()
    c1.close()
    assert parse_transcript(db_v1, "opencode") == [
        {"role": "user", "content": "V1 prompt"},
        {"role": "assistant", "content": "V1 reply"},
        {"role": "assistant", "content": "visible answer"},
        {"role": "assistant", "content": "Stored answer\nInline tail"},
    ]


def test_parse_cline_strips_environment_details_and_skips_tool_blocks(tmp_path):
    hist = tmp_path / "api_conversation_history.json"
    hist.write_text(
        json.dumps(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Fix the deploy workflow"},
                        {
                            "type": "text",
                            "text": "<environment_details>\n# VSCode Visible Files\nfoo.py\n</environment_details>",
                        },
                    ],
                },
                {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "read_file", "input": {}},
                        {"type": "text", "text": "Updated the deploy workflow."},
                    ],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
                },
            ]
        ),
        encoding="utf-8",
    )
    assert parse_cline(hist) == [
        {"role": "user", "content": "Fix the deploy workflow"},
        {"role": "assistant", "content": "Updated the deploy workflow."},
    ]
    assert {"gemini", "opencode", "cline"}.issubset(PARSERS)
