"""Behavioral contract tests for #15902 Slice 1: agent-native discovery endpoints.

Verifies the four public discovery surfaces under `website/`:
  - `/llms.txt`
  - `/llms-full.txt`
  - `/setup.md`
  - `/.well-known/mcp.json`

alongside their Cloudflare Pages `_headers` (Content-Type + CORS), registered MCP
tool parity against `config/surface-manifest.yml`, and `#3540` / `#16016`
credential-safety and harness-setup invariants.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlparse

import yaml

from tortoise.tool_registry import get_http_allowed

REPO_ROOT = Path(__file__).resolve().parent.parent
WEBSITE = REPO_ROOT / "website"
SURFACE_MANIFEST = REPO_ROOT / "config" / "surface-manifest.yml"
UPLOAD_CLASSIFICATION = REPO_ROOT / "config" / "pages-upload-classification.txt"

DISCOVERY_FILES = {
    "/llms.txt": WEBSITE / "llms.txt",
    "/llms-full.txt": WEBSITE / "llms-full.txt",
    "/setup.md": WEBSITE / "setup.md",
    "/.well-known/mcp.json": WEBSITE / ".well-known" / "mcp.json",
}

EXPECTED_CONTENT_TYPES = {
    "/llms.txt": "text/plain; charset=utf-8",
    "/llms-full.txt": "text/plain; charset=utf-8",
    "/setup.md": "text/markdown; charset=utf-8",
    "/.well-known/mcp.json": "application/json; charset=utf-8",
}


def _extracted_urls(text: str) -> set[tuple[str, str, str]]:
    urls: set[tuple[str, str, str]] = set()
    for raw in re.findall(r"https?://[^\s<>\"'`()\[\]]+", text):
        parsed = urlparse(raw.rstrip(".,;:"))
        urls.add((parsed.scheme, parsed.netloc, parsed.path.rstrip("/")))
    return urls


def _registered_mcp_tools() -> set[str]:
    manifest = yaml.safe_load(SURFACE_MANIFEST.read_text(encoding="utf-8"))
    return {
        row["name"]
        for row in manifest["rows"]
        if isinstance(row.get("name"), str) and not row["name"].startswith("sdk:")
    }


def _parse_headers(path: Path) -> dict[str, dict[str, str]]:
    blocks: dict[str, dict[str, str]] = {}
    current: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw[0].isspace():
            current = stripped
            blocks.setdefault(current, {})
        elif current is not None and ":" in stripped:
            key, val = stripped.split(":", 1)
            blocks[current][key.strip().lower()] = val.strip()
    return blocks


def test_agent_discovery_routes_headers_manifest_and_safety_contract() -> None:
    """All 4 discovery files exist, are publicly served with valid headers/JSON,
    reference only registered MCP tools, and uphold #3540 and #16016 invariants.
    """
    # 1. All 4 discovery files exist and are non-empty.
    for route, file_path in DISCOVERY_FILES.items():
        assert file_path.is_file(), f"Missing discovery artifact for {route}: {file_path}"
        assert file_path.read_text(encoding="utf-8").strip(), f"Empty discovery artifact: {route}"

    # 2. Cloudflare Pages headers declare valid Content-Type + CORS for every route,
    #    and _redirects does not hijack any discovery route.
    headers = _parse_headers(WEBSITE / "_headers")
    for route, expected_ct in EXPECTED_CONTENT_TYPES.items():
        block = headers.get(route)
        assert block is not None, f"website/_headers missing block for {route}"
        assert block.get("content-type") == expected_ct, (
            f"{route} Content-Type mismatch: got {block.get('content-type')!r}, want {expected_ct!r}"
        )
        assert block.get("access-control-allow-origin") == "*", (
            f"{route} must declare Access-Control-Allow-Origin: *"
        )

    redirect_sources = {
        line.split()[0]
        for line in (WEBSITE / "_redirects").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for route in DISCOVERY_FILES:
        assert route not in redirect_sources, f"website/_redirects must not redirect {route}"

    # 3. Upload classification marks every discovery entry as public.
    classified = {
        parts[1]: parts[0]
        for line in UPLOAD_CLASSIFICATION.read_text(encoding="utf-8").splitlines()
        if (parts := line.strip().split()) and not line.strip().startswith("#") and len(parts) == 2
    }
    for top_level in ("llms.txt", "llms-full.txt", "setup.md", ".well-known"):
        assert classified.get(top_level) == "public", (
            f"{top_level} must be classified public in config/pages-upload-classification.txt"
        )

    # 4. /.well-known/mcp.json is valid JSON pointing to canonical MCP + OAuth endpoints.
    mcp_doc = json.loads(DISCOVERY_FILES["/.well-known/mcp.json"].read_text(encoding="utf-8"))
    assert mcp_doc["mcp"]["endpoint"] == "https://api.premiselabs.co/mcp"
    assert mcp_doc["mcp"]["client_config_type"] == "http"
    assert mcp_doc["authentication"]["preferred"] == "oauth2"
    assert mcp_doc["authentication"]["credential_safety"]["secrets_never_through_llm"] is True
    assert mcp_doc["authentication"]["credential_safety"]["oauth_browser_handoff"] is True
    oauth = mcp_doc["authentication"]["oauth"]
    assert oauth["protected_resource_metadata"] == (
        "https://api.premiselabs.co/.well-known/oauth-protected-resource/mcp"
    )
    assert oauth["authorization_server_metadata"] == (
        "https://api.premiselabs.co/.well-known/oauth-authorization-server/mcp"
    )
    assert oauth["authorization_endpoint"] == "https://api.premiselabs.co/oauth/authorize"
    assert oauth["token_endpoint"] == "https://api.premiselabs.co/oauth/token"
    assert oauth["registration_endpoint"] == "https://api.premiselabs.co/register"
    assert "S256" in oauth["code_challenge_methods_supported"]

    # 5. Registered MCP tool parity against config/surface-manifest.yml.
    registered_tools = _registered_mcp_tools()
    assert registered_tools, "Expected registered MCP tools in config/surface-manifest.yml"

    tool_re = re.compile(r"`(tortoise_[a-z0-9_]+)`")
    for route in ("/llms.txt", "/llms-full.txt", "/setup.md"):
        text = DISCOVERY_FILES[route].read_text(encoding="utf-8")
        referenced = set(tool_re.findall(text))
        unknown = sorted(referenced - registered_tools)
        assert not unknown, (
            f"{route} references unregistered or retired MCP tool(s): {unknown}"
        )

    llms_full_text = DISCOVERY_FILES["/llms-full.txt"].read_text(encoding="utf-8")
    llms_full_tools = set(tool_re.findall(llms_full_text))
    missing_from_full = sorted(registered_tools - llms_full_tools)
    assert not missing_from_full, (
        f"/llms-full.txt is missing registered MCP tool(s): {missing_from_full}"
    )
    # Tools the hosted HTTP endpoint does not serve must be labelled stdio-only,
    # and the hosted-served subset must not be labelled that way.
    http_tools = get_http_allowed()
    assert http_tools < registered_tools, (
        "expected a non-empty stdio-only subset of the registered MCP tools"
    )
    for line in llms_full_text.splitlines():
        for tool in tool_re.findall(line):
            is_stdio_only = "stdio-only" in line
            assert is_stdio_only == (tool not in http_tools), (
                f"/llms-full.txt mislabels {tool}: hosted_http={tool in http_tools}, "
                f"stdio-only marker present={is_stdio_only}"
            )

    # 6. Content, #3540 credential-safety, and #16016 harness-setup invariants.
    llms_txt = DISCOVERY_FILES["/llms.txt"].read_text(encoding="utf-8")
    llms_urls = _extracted_urls(llms_txt)
    assert ("https", "api.premiselabs.co", "/mcp") in llms_urls
    assert "/llms-full.txt" in llms_txt
    assert "/setup.md" in llms_txt
    assert "/.well-known/mcp.json" in llms_txt
    assert re.search(r"when to use", llms_txt, re.IGNORECASE)
    assert re.search(r"when not to use", llms_txt, re.IGNORECASE)
    assert ("https", "app.premiselabs.co", "") in llms_urls

    setup_md = DISCOVERY_FILES["/setup.md"].read_text(encoding="utf-8")
    setup_urls = _extracted_urls(setup_md)
    assert "harness" in setup_md.lower(), "#16016 requires keeping the term 'harness'"
    assert "~/.gemini/config/mcp_config.json" in setup_md
    assert ("https", "api.premiselabs.co", "/mcp") in setup_urls
    assert ("https", "app.premiselabs.co", "") in setup_urls
    assert re.search(r"password manager|secret store", setup_md, re.IGNORECASE)
    assert re.search(r"never.*pass.*secrets.*through the llm|never.*paste", setup_md, re.IGNORECASE)
    # Never instruct pasting a literal API key placeholder or using invalid client config type.
    assert "tt_YOUR_KEY" not in setup_md
    assert '"type": "streamable-http"' not in setup_md
    # The MCP-only section must not invoke local-install commands (they install
    # capture hooks / edit instruction files / copy plugins — opt-in only).
    mcp_only, _, _ = setup_md.partition("## 3. Optional Local Add-Ons")
    assert "## 3. Optional Local Add-Ons" in setup_md
    for local_cmd in (
        "tortoise install ",
        "tortoise onboard ",
        "claude plugin",
        "uv tool install",
        "install-tortoise-skills.sh",
        "tortoise.mcp_bridge",
        "tortoise-mcp-bridge",
    ):
        assert local_cmd not in mcp_only, (
            f"MCP-only setup section must not invoke local installer {local_cmd!r}"
        )

    # 7. README exposes the copyable 1-line coding-agent setup prompt.
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    readme_urls = _extracted_urls(readme)
    assert ("https", "premiselabs.co", "/setup.md") in readme_urls
