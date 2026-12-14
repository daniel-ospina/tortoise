"""Coverage for the self-hosted onboarding prompt reference (#544)."""
from __future__ import annotations

import os
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_onboard_completion_prints_prompt_url(capsys):
    """`tortoise onboard` must print the canonical onboarding prompt URL after
    completion so self-hosted users can paste it into their agent (#544)."""
    from tortoise import __main__ as m

    class _Args:
        path = None
        cmd = "onboard"

    with mock.patch.object(m, "_cmd_init", return_value=0), \
         mock.patch.object(m, "_cmd_demo", return_value=0), \
         mock.patch.object(m, "_cmd_doctor", return_value=0), \
         mock.patch("subprocess.run") as fake_run, \
         mock.patch("tortoise.__main__._cmd_index_github", return_value=0):
        fake_run.return_value.returncode = 1  # not a git repo → skip index
        rc = m._cmd_onboard(_Args())

    assert rc == 0
    captured = capsys.readouterr()
    assert "Onboarding complete." in captured.out
    assert "https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md" in captured.out
    # #4365: the SURFACE DELIVERY claim must be pinned, not just the URL — the
    # wording is what tells the user this is a document the agent reads rather
    # than a skill to install. Reverting it left every test green.
    assert "Onboarding instructions" in captured.out, (
        "`tortoise onboard` must present onboarding as instructions")
    # #3502: the completion banner advertises an extension, so it must name the
    # one the installer actually ships. DERIVED, never retyped — the phantom
    # `tortoise-context` name lived in this banner too.
    from tortoise.capture_install import PI_EXTENSION_NAME

    assert f"{PI_EXTENSION_NAME} extension" in captured.out, (
        "the onboard banner must name the real capture extension")
    assert "tortoise-context" not in captured.out


@pytest.fixture
def isolated_init_stores(monkeypatch, tmp_path):
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    monkeypatch.chdir(project)
    return home, project


def test_init_prints_onboarding_as_instructions_not_a_skill(capsys, isolated_init_stores):
    """#4365: `tortoise init` must present onboarding as INSTRUCTIONS the agent
    reads — never a skill to install. Pinned because the framing IS the change,
    and reverting the wording broke no test anywhere in the suite.

    An offline validation failure (URLError) is a warn-and-save path, so init
    completes and reaches the human-readable reference block."""
    import json
    import urllib.error
    from pathlib import Path

    from tortoise import __main__ as m

    home, project = isolated_init_stores
    assert Path.home() == home

    global_store = home / ".tortoise" / "credentials.json"
    global_store.parent.mkdir(parents=True)
    sentinel_bytes = (
        b'{"api_key": "tt_existing_global_key", '
        b'"api_url": "https://global.invalid"}\n'
    )
    global_store.write_bytes(sentinel_bytes)

    with mock.patch("urllib.request.urlopen",
                    side_effect=urllib.error.URLError("offline")):
        rc = m.main(["init", "--yes", "--api-key", "tt_onboarding_test_key"])

    out = capsys.readouterr().out
    assert rc == 0, out
    local_store = project / ".tortoise"
    assert local_store.is_file()
    local_config = json.loads(local_store.read_text())
    assert local_config["api_key"] == "tt_onboarding_test_key"
    assert local_config["api_url"] == "https://api.premiselabs.co"
    assert global_store.read_bytes() == sentinel_bytes
    assert "── Onboarding instructions ──" in out
    assert "never an installed skill" in out
    assert ("https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md"
            in out)


@pytest.mark.embedded_only  # Epic #1647: tests the EMBEDDED install guidance (falkordblite) — under a URI the CLI correctly prefers URI mode and the embedded guidance is unreachable (D14-class)
def test_init_missing_falkordblite_prints_install_guidance(capsys):
    """`tortoise init` with no embedded backend must print actionable install
    guidance naming falkordblite (anti-regression: #450 fixed it, #442's
    automated fixer reverted it, #706 re-fixed — issue #716).

    Simulates the missing-dep environment: falkordb unimportable (Docker
    branch passes) and FalkorProjection raising ImportError (falkordblite
    absent). The guidance must be reachable — not shadowed by an import-time
    crash in tortoise/__init__.py — and must name the real package.
    """
    from tortoise import __main__ as m

    class _Args:
        path = None
        api_key = None

    with mock.patch.dict(sys.modules, {"falkordb": None}), \
         mock.patch("tortoise.projection.FalkorProjection",
                    side_effect=ImportError("falkordblite missing")):
        rc = m._cmd_init(_Args())

    assert rc == 1
    out = capsys.readouterr().out
    assert "falkordblite" in out
    assert "pip install falkordb" in out
    assert "pip install falkordblite" in out
    assert "pip install redislite" not in out  # stale guidance must not regress
