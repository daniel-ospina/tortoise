"""The GitHub Copilot plugin manifest (tortoise#17969).

`.copilot-plugin/plugin.json` is the Copilot-specific manifest requested by the
issue (beads parity). Copilot CLI also reads the root `plugin.json` / legacy
`.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`, so this file
pins the shared artifact contract: a valid legacy manifest carrying the keyless
OAuth MCP (`.mcp.json`), the two core skills (`skills/`), and `hooks: {}` so the
Claude-only capture hooks never run inside Copilot.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from tortoise import hermes_config
from tortoise.oauth import mcp_resource_url

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "tortoise"
MANIFEST = PLUGIN_DIR / ".copilot-plugin" / "plugin.json"
MCP_CONFIG = PLUGIN_DIR / ".mcp.json"
SKILLS = ("how-to-use-tortoise", "tortoise-decide")


def _load(path: Path) -> dict:
    assert path.is_file(), f"{path} is missing — the Copilot plugin bundle is incomplete"
    return json.loads(path.read_text(encoding="utf-8"))


def test_manifest_is_a_valid_legacy_copilot_manifest():
    manifest = _load(MANIFEST)
    assert manifest["name"] == "tortoise"
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", manifest["name"])
    for key in ("version", "description", "author", "homepage", "repository",
                "license", "keywords"):
        assert manifest.get(key), f"plugin.json must declare {key!r}"
    assert manifest["author"]["name"]
    assert "$schema" not in manifest, (
        "a `$schema` switches Copilot to Agent Plugins semantics where the "
        "component path fields below are ignored; this bundle uses the legacy "
        "Copilot manifest fields so `.mcp.json`/`skills` stay loadable")
    assert manifest["skills"] == "./skills/"
    assert manifest["mcpServers"] == "./.mcp.json"
    assert manifest["hooks"] == {}, (
        "the plugin root has `hooks/hooks.json` (the Claude capture seam); "
        "Copilot's legacy manifest must override it with `{}` so Claude hooks "
        "do not run in Copilot")
    assert (PLUGIN_DIR / manifest["skills"]).is_dir()
    assert (PLUGIN_DIR / manifest["mcpServers"]).resolve() == MCP_CONFIG.resolve()


def test_manifest_version_tracks_the_package_version():
    import tomllib

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert _load(MANIFEST)["version"] == pyproject["project"]["version"]


def test_mcp_config_is_the_keyless_canonical_oauth_resource():
    servers = _load(MCP_CONFIG)["mcpServers"]
    assert list(servers) == ["tortoise"]
    server = servers["tortoise"]
    assert server["type"] == "http"
    url = server["url"]
    assert url == mcp_resource_url(url[: -len("/mcp")])
    assert url == hermes_config.MCP_URL
    assert "bearer" not in json.dumps(_load(MCP_CONFIG)).lower()


def test_bundled_skills_are_the_two_core_skills():
    bundled = sorted(p.name for p in (PLUGIN_DIR / "skills").iterdir() if p.is_dir())
    assert bundled == sorted(SKILLS)
    for name in SKILLS:
        assert (PLUGIN_DIR / "skills" / name / "SKILL.md").is_file()
