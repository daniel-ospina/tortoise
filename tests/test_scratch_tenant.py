"""`#15492` — a box's default environment must not be able to write a production tenant's memory.

The incident (`#15446`) was an ad-hoc capture probe, run outside pytest, that used the box's AMBIENT
credential and appended synthetic claims to the live tenant's graph. The fix is that the credential
is not ambient, so there is nothing to police.

The server-side half — a credential carrying only `graphs:read` gets `403 INSUFFICIENT_SCOPE` on
`POST /v1/sessions` — is ALREADY pinned against a real minted key by
`tests/test_tenancy_spine.py::test_read_only_key_write_denied_everywhere` (points, sessions, dream,
ingest). It is not re-proved here: one behaviour, one test.

What this file proves is the destination half, in two behaviours:

1. **A production credential is not a disposable target.** `run` refuses when the store it would put
   in force carries the same key or team as an ambient credential, and refuses a store this tool did
   not plant. An env-sourced ambient key carries no team, so the KEY comparison is what catches the
   shape every fleet box actually has.
2. **`run` puts the disposable credential in force — and keeps it there for a child that `cd`s.**
   The ambient names are removed. The disposable key is passed in the environment (which is what makes
   the guarantee hold when the cwd-relative `./.tortoise` stops resolving), so the assertion is that
   the resolved credential is the scratch one *after* a directory change — where the global store
   would otherwise answer.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

from tools import scratch_tenant


def _scratch_store(path, *, org_id, api_key="tt_scratch_key", minted=True):
    payload = {"api_key": api_key, "api_url": "https://api.example.test",
               "org_id": org_id, "org_name": f"agent-{org_id}"}
    if minted:
        payload["minted_by"] = scratch_tenant.MINT_MARKER
    path.write_text(json.dumps(payload))
    path.chmod(0o600)


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """A checkout with no store and no ambient credential — each test sets only what it needs."""
    for name in (*scratch_tenant.AMBIENT_KEY_NAMES, *scratch_tenant.AMBIENT_URL_NAMES):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "home" / ".tortoise").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_run_refuses_a_store_that_is_not_a_disposable_target(clean_env, capsys):
    """Three triggers, one behaviour: the credential in `./.tortoise` is not a throwaway.

    (a) the same team as the ambient store — it IS the production credential;
    (b) the same KEY as an env-sourced ambient credential — the shape `~/keys.env` produces, where
        no team is attached to the env value at all;
    (c) no `minted_by` marker — a store nobody's tool planted.
    """
    _scratch_store(clean_env / "home" / ".tortoise" / "credentials.json", org_id="org-production")

    for setup, expected in (
        (lambda: _scratch_store(clean_env / ".tortoise", org_id="org-production"),
         "not a disposable target"),
        (lambda: (os.environ.__setitem__("TORTOISE_API_KEY", "tt_production"),
                  _scratch_store(clean_env / ".tortoise", org_id="org-throwaway",
                                 api_key="tt_production")),
         "SAME key as the ambient credential"),
        (lambda: _scratch_store(clean_env / ".tortoise", org_id="org-throwaway", minted=False),
         "was not planted by this tool"),
    ):
        os.environ.pop("TORTOISE_API_KEY", None)
        setup()
        assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN')"]) == 1
        captured = capsys.readouterr()
        assert "MUST NOT RUN" not in captured.out, captured
        assert expected in captured.err, captured.err


def test_run_puts_the_disposable_credential_in_force(clean_env):
    """The child resolves the scratch credential, and still does after changing directory."""
    _scratch_store(clean_env / ".tortoise", org_id="org-throwaway")
    child = (
        "import json, os, tempfile\n"
        "from tortoise import mcp_client\n"
        "os.chdir(tempfile.mkdtemp())\n"  # a child that leaves the checkout must not fall through
        "conn = mcp_client.resolve_connection()\n"
        "print(json.dumps({'key': conn.key, 'source': conn.source,\n"
        "                  'mcp_name': os.environ.get('TORTOISE_MCP_API_KEY'),\n"
        "                  'url_seam': os.environ.get('TORTOISE_MCP_URL')}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-m", "tools.scratch_tenant", "run", "--", sys.executable, "-c", child],
        cwd=clean_env, capture_output=True, text=True,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(clean_env / "home"),
             "PYTHONPATH": str(pathlib.Path(__file__).resolve().parents[1]),
             "TORTOISE_API_KEY": "tt_ambient_must_not_reach_the_child",
             "TORTOISE_MCP_API_KEY": "tt_ambient_must_not_reach_the_child",
             "TORTOISE_MCP_URL": "https://ambient.example.test"},
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["key"] == "tt_scratch_key", payload
    assert payload["mcp_name"] is None, payload
    assert payload["url_seam"] is None, payload
