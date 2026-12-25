"""The portable Agent Plugin / Grok Build bundle: shape, parity, and OAuth MCP.

A portable Agent Plugin bundles the hosted OAuth MCP server (``.mcp.json``) and
the three served Tortoise skills (``skills/``) into one installable unit,
declared by the canonical root ``plugin.json`` and listed in
``.grok-plugin/marketplace.json``. Because the bundle shares ``skills/`` and
``.mcp.json`` with the Claude and Codex plugin manifests in the same directory,
this file pins:

1. ``plugins/tortoise/plugin.json`` is valid where Grok Build (and other
   Agent Plugins loaders) reads it first (kebab-case name, metadata,
   ``skills: "./skills/"``, ``mcpServers: "./.mcp.json"``);
2. ``hooks`` is explicitly declared as ``{}`` so Grok Build's default
   ``hooks/hooks.json`` discovery does not run the Claude Code seam
   (``--harness claude``) inside Grok Build;
3. ``.mcp.json`` is the shared, keyless, canonical OAuth resource URL with no
   embedded bearer token or API key;
4. ``.grok-plugin/marketplace.json`` lists ``tortoise`` under ``premise-labs``
   at ``./plugins/tortoise`` with the catalog fields Grok Build displays;
5. the bundled skills match the served documents under
   ``website/apps/dashboard/public/skills/``.

What this file does not claim: it cannot prove a live Grok Build binary loads
the marketplace, completes OAuth, or surfaces the skills. Those need a live
install.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from tortoise import hermes_config
from tortoise.oauth import mcp_resource_url

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "tortoise"
MANIFEST = PLUGIN_DIR / "plugin.json"
MCP_CONFIG = PLUGIN_DIR / ".mcp.json"
MARKETPLACE = REPO_ROOT / ".grok-plugin" / "marketplace.json"
SKILLS_SOURCE = (
    REPO_ROOT / "website" / "apps" / "dashboard" / "public" / "skills"
)

#: The three skills the plugin bundles: the served set. Onboarding is a
#: one-time setup flow, never installed (#4365).
PLUGIN_SKILLS = ("how-to-use-tortoise", "tortoise-decide", "tortoise-file-finding")

#: Permitted MD040 fence-tag differences from the served documents (empty).
SKILL_FENCE_TAG_SITES = {
    "how-to-use-tortoise": (),
    "tortoise-decide": (),
    "tortoise-file-finding": (),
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
        "the portable manifest must point at the root skills/ directory")
    assert manifest["mcpServers"] == "./.mcp.json", (
        "the portable manifest must reference the shared .mcp.json")
    assert (PLUGIN_DIR / manifest["skills"]).is_dir()
    assert (PLUGIN_DIR / manifest["mcpServers"]).resolve() == MCP_CONFIG.resolve()


def test_manifest_overrides_default_hooks_discovery():
    """Grok Build discovers ``hooks/hooks.json`` when the manifest defines no
    ``hooks``; this plugin root's file is the CLAUDE capture seam, so the root
    manifest must declare ``hooks`` explicitly to replace that default and run
    no Claude hooks (``--harness claude``) inside Grok Build."""
    manifest = _load(MANIFEST)
    assert "hooks" in manifest, (
        "the root manifest must declare `hooks` explicitly — otherwise Grok "
        "Build loads plugins/tortoise/hooks/hooks.json, which is the Claude seam")
    assert manifest["hooks"] == {}, manifest["hooks"]
    claude_hooks = _load(PLUGIN_DIR / "hooks" / "hooks.json")
    assert "hooks" in claude_hooks, (
        "hooks/hooks.json is the Claude seam this override exists to avoid")


def test_manifest_version_tracks_the_package_version():
    import tomllib

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    assert _load(MANIFEST)["version"] == version
    (entry,) = _load(MARKETPLACE)["plugins"]
    assert entry["version"] == version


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
    assert marketplace["owner"]["name"]
    (entry,) = marketplace["plugins"]
    assert entry["name"] == _load(MANIFEST)["name"], (
        "the marketplace entry name and manifest name must match")
    source = entry["source"]
    assert isinstance(source, str)
    assert source.startswith("./") and ".." not in source
    assert (REPO_ROOT / source).resolve() == PLUGIN_DIR.resolve(), (
        f"{source} must resolve to the plugin directory in this repo")
    assert entry["category"]
    assert entry["homepage"].startswith("https://")
    assert isinstance(entry["keywords"], list) and entry["keywords"]
    assert isinstance(entry["domains"], list) and entry["domains"]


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
