"""The Codex plugin bundle (tortoise#16781): shape, parity, and the OAuth MCP.

A Codex plugin bundles the hosted OAuth MCP server (``.mcp.json``) and the three
served Tortoise skills (``skills/``) into one installable unit, declared by
``.codex-plugin/plugin.json`` and listed in ``.agents/plugins/marketplace.json``.
The bundle is a COPY of artifacts that live elsewhere in this repo, so this file
pins, as DECLARED VALUES and byte comparisons:

1. the manifest is valid where the Codex plugin loader reads it (name/version
   and metadata, ``skills: "./skills/"``, ``mcpServers: "./.mcp.json"``);
2. ``.mcp.json`` is the shared, keyless, canonical OAuth resource URL — no
   bearer token or API key is embedded;
3. the bundled skills are the served documents with exactly the pinned fence
   tags added (the same six sites the Claude plugin pins);
4. the repo marketplace lists ``tortoise`` under ``premise-labs`` at the path
   that exists, with the install policy fields Codex requires.

⛔ WHAT THIS FILE DOES NOT CLAIM: it cannot prove a live Codex CLI or Desktop
loads the marketplace, expands the plugin's MCP server, or surfaces the skills.
Those need a live install.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from tortoise import hermes_config
from tortoise.oauth import mcp_resource_url

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "tortoise"
MANIFEST = PLUGIN_DIR / ".codex-plugin" / "plugin.json"
MCP_CONFIG = PLUGIN_DIR / ".mcp.json"
MARKETPLACE = REPO_ROOT / ".agents" / "plugins" / "marketplace.json"
SKILLS_SOURCE = (
    REPO_ROOT / "website" / "apps" / "dashboard" / "public" / "skills"
)

#: The three skills the plugin bundles: the served set. Onboarding is a
#: one-time setup flow, never installed (#4365).
PLUGIN_SKILLS = ("how-to-use-tortoise", "tortoise-decide")

#: The six MD040 fence sites in the served documents, tagged ``text`` in the
#: bundled copy — identical to the pin in ``tests/test_claude_plugin_bundle.py``.
SKILL_FENCE_TAG_SITES = {
    "how-to-use-tortoise": (),
    "tortoise-decide": (),
}


def _load(path: Path) -> dict:
    assert path.is_file(), f"{path} is missing — the plugin bundle is incomplete"
    return json.loads(path.read_text(encoding="utf-8"))


def test_manifest_declares_a_valid_name_metadata_and_components():
    manifest = _load(MANIFEST)

    assert manifest["name"] == "tortoise"
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", manifest["name"]), (
        "a plugin name must be kebab-case — it is the install id and the "
        "namespace for the bundled skills")
    for key in ("version", "description", "homepage", "repository", "license"):
        assert manifest.get(key), f"plugin.json must declare {key!r}"
    assert manifest["author"]["name"], "author.name is required"
    assert manifest["skills"] == "./skills/", (
        "the compatibility manifest must point at the root skills/ directory")
    assert manifest["mcpServers"] == "./.mcp.json", (
        "the compatibility manifest must reference the shared .mcp.json")
    assert (PLUGIN_DIR / manifest["skills"]).is_dir()
    assert (PLUGIN_DIR / manifest["mcpServers"]).resolve() == MCP_CONFIG.resolve()


def test_manifest_overrides_default_hooks_discovery():
    """Codex discovers ``hooks/hooks.json`` when the manifest defines no
    ``hooks``; this plugin root's file is the CLAUDE capture seam, so the
    Codex manifest must declare its own hooks file explicitly to replace that
    default and never run Claude hooks (``--harness claude``) inside Codex.

    #17970: the Codex plugin now bundles its own compaction-survival hooks
    (PreCompact + PostCompact -> the same shared compact.sh script), so the
    manifest points at ``.codex-plugin/hooks.json`` rather than ``{}``.  The
    test still asserts the override cannot point at the Claude seam."""
    manifest = _load(MANIFEST)
    assert "hooks" in manifest, (
        "the Codex manifest must declare `hooks` explicitly — otherwise Codex "
        "loads plugins/tortoise/hooks/hooks.json, which is the Claude seam")
    hooks_ref = manifest["hooks"]
    assert hooks_ref != {}, manifest["hooks"]
    assert isinstance(hooks_ref, str) and hooks_ref.startswith("./.codex-plugin/"), hooks_ref
    hooks_path = (PLUGIN_DIR / hooks_ref).resolve()
    assert hooks_path.is_file(), hooks_path
    assert PLUGIN_DIR.resolve() in hooks_path.parents
    codex_hooks = _load(hooks_path)
    assert set(codex_hooks["hooks"]) == {"PreCompact", "PostCompact"}
    for event in ("PreCompact", "PostCompact"):
        (entry,) = codex_hooks["hooks"][event]
        (handler,) = entry["hooks"]
        assert handler["type"] == "command"
        assert "${PLUGIN_ROOT}" in handler["command"]
        expected_phase = "pre" if event == "PreCompact" else "post"
        assert handler["command"].endswith(f'compact.sh" {expected_phase}')
        script = hooks_path.parent / "scripts" / "compact.sh"
        assert script.is_file(), script
        assert script.read_bytes() == (
            REPO_ROOT / "tortoise" / "codex-hooks" / "compact.sh").read_bytes()
    claude_hooks = _load(PLUGIN_DIR / "hooks" / "hooks.json")
    assert "hooks" in claude_hooks, (
        "hooks/hooks.json is the Claude seam this override exists to avoid")


def test_manifest_version_tracks_the_package_version():
    import tomllib

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert _load(MANIFEST)["version"] == pyproject["project"]["version"]


def test_mcp_config_is_the_keyless_canonical_oauth_resource():
    document = _load(MCP_CONFIG)
    servers = document["mcpServers"]
    assert list(servers) == ["tortoise"], servers
    server = servers["tortoise"]
    assert server["type"] == "http", server
    url = server["url"]
    assert url == mcp_resource_url(url[: -len("/mcp")]), (
        "the URL must equal the RFC 8707 resource indicator the server "
        "advertises byte for byte (#2864/#2849)")
    assert url == hermes_config.MCP_URL
    assert url == "https://api.premiselabs.co/mcp"
    serialized = json.dumps(document).lower()
    for forbidden in ("bearer", "authorization", "api_key", "api-key", "token"):
        assert forbidden not in serialized, (
            f"{forbidden!r} in .mcp.json — the hosted plugin entry is "
            "keyless OAuth and must embed no credential")


def test_marketplace_lists_the_plugin_under_premise_labs():
    marketplace = _load(MARKETPLACE)
    assert marketplace["name"] == "premise-labs"
    assert marketplace["interface"]["displayName"]
    (entry,) = marketplace["plugins"]
    assert entry["name"] == _load(MANIFEST)["name"], (
        "the marketplace entry name and manifest name must match")
    source = entry["source"]
    assert source["source"] == "local"
    assert source["path"].startswith("./") and ".." not in source["path"]
    assert (REPO_ROOT / source["path"]).resolve() == PLUGIN_DIR.resolve(), (
        f"{source['path']} must resolve to the plugin directory in this repo")
    assert entry["policy"]["installation"] in {
        "AVAILABLE", "INSTALLED_BY_DEFAULT", "NOT_AVAILABLE"}
    assert entry["policy"]["authentication"] in {"ON_INSTALL", "ON_USE"}
    assert entry["category"]


def test_bundled_skills_match_the_served_set_except_the_pinned_fence_tags():
    bundled = sorted(p.name for p in (PLUGIN_DIR / "skills").iterdir() if p.is_dir())
    assert bundled == sorted(PLUGIN_SKILLS)
    for name in PLUGIN_SKILLS:
        shipped = (PLUGIN_DIR / "skills" / name / "SKILL.md").read_text(
            encoding="utf-8").splitlines()
        served = (SKILLS_SOURCE / name / "SKILL.md").read_text(
            encoding="utf-8").splitlines()
        assert len(shipped) == len(served), (
            f"{name}/SKILL.md: the bundled copy must not add or drop a line")
        changed = []
        for number, (before, after) in enumerate(
                zip(served, shipped, strict=True), start=1):
            if before == after:
                continue
            assert (before, after) == ("```", "```text"), (
                f"{name}/SKILL.md:{number}: the only permitted difference from "
                f"the served document is an opening fence gaining the `text` "
                f"tag — got {before!r} -> {after!r}")
            changed.append(number)
        assert tuple(changed) == SKILL_FENCE_TAG_SITES[name], (
            f"{name}/SKILL.md: expected exactly {SKILL_FENCE_TAG_SITES[name]}, "
            f"found {tuple(changed)}")
