from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
import tomllib

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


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


def test_ui_bundle_rejects_path_traversal_and_ships_in_package_data() -> None:
    from tortoise.ui_bundles import load_ui_bundle

    with pytest.raises(ValueError):
        load_ui_bundle("../secret")

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_data = pyproject["tool"]["setuptools"]["package-data"]
    assert pkg_data.get("tortoise.ui_bundles") == ["*.html"]

    manifest_in = (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    assert "include tortoise/ui_bundles/*.html" in manifest_in
