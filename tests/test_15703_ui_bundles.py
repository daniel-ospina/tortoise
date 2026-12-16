from __future__ import annotations

import hashlib
import re
import tomllib
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SENSE_MAKING_SRC_DIR = REPO_ROOT / "website" / "apps" / "dashboard" / "src" / "sense-making-ui"
SOURCE_SUFFIXES = {".js", ".jsx", ".css", ".html"}
SOURCE_HASH_META_RE = re.compile(
    r'<meta name="tortoise-source-hash" content="([0-9a-f]{64})" />'
)


def _sense_making_source_hash() -> str:
    """Mirror of senseMakingSourceHash() in build-mcp-apps.mjs."""
    entries = sorted(
        (p.relative_to(SENSE_MAKING_SRC_DIR).as_posix(), p)
        for p in SENSE_MAKING_SRC_DIR.rglob("*")
        if p.is_file() and p.suffix in SOURCE_SUFFIXES
    )
    chunks: list[bytes] = []
    for rel, path in entries:
        chunks.append(rel.encode("utf-8"))
        chunks.append(b"\0")
        chunks.append(path.read_bytes())
        chunks.append(b"\0")
    return hashlib.sha256(b"".join(chunks)).hexdigest()


class _AssetAuditParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.external_scripts: list[str] = []
        self.external_links: list[str] = []
        self.inline_scripts: list[str] = []
        self.inline_styles: list[str] = []
        self._in_script = False
        self._in_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "script":
            src = attr_map.get("src")
            if src:
                self.external_scripts.append(src)
            else:
                self._in_script = True
        elif tag == "link":
            href = attr_map.get("href")
            if href:
                self.external_links.append(href)
        elif tag == "style":
            self._in_style = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False
        elif tag == "style":
            self._in_style = False

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self.inline_scripts.append(data)
        elif self._in_style:
            self.inline_styles.append(data)


@pytest.mark.parametrize("name", ["decision-card", "goal-cascade-card"])
def test_ui_bundle_is_self_contained_inline_and_tenant_free(name: str) -> None:
    from tortoise.ui_bundles import load_ui_bundle

    html = load_ui_bundle(name)
    assert isinstance(html, str)
    raw_bytes = html.encode("utf-8")
    assert 1_000 < len(raw_bytes) < 200 * 1024, f"{name}.html size {len(raw_bytes)} outside expected single-file bounds"
    assert "<!doctype html>" in html.lower()

    parser = _AssetAuditParser()
    parser.feed(html)
    assert parser.external_scripts == [], f"External <script src> forbidden: {parser.external_scripts}"
    assert parser.external_links == [], f"External <link href> forbidden: {parser.external_links}"
    assert "".join(parser.inline_scripts).strip(), "Expected bundled inline script"
    styles = "".join(parser.inline_styles)
    assert "@import" not in styles.lower(), "CSS @import forbidden inside self-contained MCP App bundle"

    for forbidden in ("org-", "team-sm-", "http://127.0.0.1", "http://localhost"):
        assert forbidden not in html, f"Bundle must remain static and tenant-free (found {forbidden!r})"


def test_ui_bundles_match_their_shared_source_freshness_marker() -> None:
    from tortoise.ui_bundles import load_ui_bundle

    expected = _sense_making_source_hash()
    for name in ("decision-card", "goal-cascade-card"):
        html = load_ui_bundle(name)
        match = SOURCE_HASH_META_RE.search(html)
        assert match is not None, (
            f"{name}.html lacks the tortoise-source-hash marker — "
            "regenerate with `npm run build:mcp-apps`"
        )
        assert match.group(1) == expected, (
            f"{name}.html is stale against src/sense-making-ui/ "
            f"(bundle={match.group(1)[:12]} source={expected[:12]}) — "
            "run `npm run build:mcp-apps`"
        )


def test_ui_bundle_rejects_path_traversal_and_ships_in_package_data() -> None:
    from tortoise.ui_bundles import load_ui_bundle

    with pytest.raises(ValueError):
        load_ui_bundle("../secret")

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_data = pyproject["tool"]["setuptools"]["package-data"]
    assert pkg_data.get("tortoise.ui_bundles") == ["*.html"]

    manifest_in = (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    assert "include tortoise/ui_bundles/*.html" in manifest_in
