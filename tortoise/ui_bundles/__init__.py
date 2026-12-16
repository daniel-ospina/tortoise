"""Single-file HTML bundles for FastMCP ui:// MCP App resources (#15703)."""

from __future__ import annotations

from importlib import resources

ALLOWED_UI_BUNDLES = frozenset({"decision-card", "goal-cascade-card"})


def load_ui_bundle(name: str) -> str:
    """Return the static self-contained HTML document for an allowlisted MCP App bundle."""
    if name not in ALLOWED_UI_BUNDLES:
        raise ValueError(f"Unknown UI bundle {name!r}; expected one of {sorted(ALLOWED_UI_BUNDLES)}")
    bundle_file = resources.files(__package__).joinpath(f"{name}.html")
    return bundle_file.read_text(encoding="utf-8")


__all__ = ["ALLOWED_UI_BUNDLES", "load_ui_bundle"]
