"""`#15492` — a box's default environment must not be able to write a production tenant's memory.

The incident (`#15446`) was an ad-hoc capture probe, run outside pytest, that used the box's AMBIENT
credential and appended synthetic claims to the live tenant's graph. The fix is that the credential
is not ambient, so there is nothing to police.

The server-side half — a credential carrying only `graphs:read` gets `403 INSUFFICIENT_SCOPE` on the
write handlers — is ALREADY pinned against a real minted key by
`tests/test_tenancy_spine.py::test_read_only_key_write_denied_everywhere` (points, sessions, dream,
ingest). It is not re-proved here: one behaviour, one test.

What this file proves is the destination half, in two behaviours:

1. **A production credential is not a disposable target.** `run` refuses when the store it would put
   in force carries the same KEY as an ambient credential, when it carries the same TEAM as one, and
   when this tool did not plant it. An env-sourced ambient key carries no team at all, so the key
   comparison is what catches the shape every fleet box actually has (`~/keys.env`).
2. **`run` puts the disposable credential AND its endpoint in force, even for a child that `cd`s.**
   The ambient names are removed; the store's key + both endpoint names replace them (the CLI/SDK read
   `TORTOISE_API_URL`, `mcp_client` reads `TORTOISE_MCP_URL` — they are not interchangeable). The
   assertion is made from a child that changes directory, where the cwd-relative `./.tortoise` stops
   resolving and the global store would otherwise answer.
"""
from __future__ import annotations

import json
import sys

import pytest

from tools import scratch_tenant


def _store(path, *, org_id, api_key="tt_scratch_key", minted=True):
    payload = {"api_key": api_key, "api_url": "https://scratch.example.test",
               "org_id": org_id, "org_name": f"agent-{org_id}"}
    if minted:
        payload["minted_by"] = scratch_tenant.MINT_MARKER
    path.write_text(json.dumps(payload))
    path.chmod(0o600)


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """A checkout with no store and no ambient credential — each test sets only what it needs.

    `_repo_root` is pinned to `tmp_path` so the test never touches the real checkout's `./.tortoise`
    (a CI basetemp inside the tree would otherwise resolve to the worktree root and clobber a live
    lane's scratch store).
    """
    for name in (*scratch_tenant.AMBIENT_KEY_NAMES, *scratch_tenant.AMBIENT_URL_NAMES):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(scratch_tenant, "_repo_root", lambda: tmp_path)
    (tmp_path / "home" / ".tortoise").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_run_refuses_a_store_that_is_not_a_disposable_target(clean_env, monkeypatch, capsys):
    """Three triggers, one behaviour: the credential in `./.tortoise` is not a throwaway.

    (a) the same KEY as an env-sourced ambient credential — the shape `~/keys.env` produces, where no
        team is attached to the env value at all;
    (b) the same TEAM as the ambient store — a different key, but the production tenant;
    (c) no `minted_by` marker — a store nobody's tool planted.
    """
    scratch = clean_env / ".tortoise"
    home_store = clean_env / "home" / ".tortoise" / "credentials.json"

    # (a) same KEY, ambient from the environment.
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_production_key")
    _store(scratch, org_id="org-throwaway", api_key="tt_production_key")
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN')"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out, captured
    assert "SAME key as the ambient credential" in captured.err, captured.err
    monkeypatch.delenv("TORTOISE_API_KEY")

    # (b) same TEAM, ambient from the global store — a DIFFERENT key, so only the team check fires.
    _store(home_store, org_id="org-production", api_key="tt_production_key")
    _store(scratch, org_id="org-production", api_key="tt_a_different_key")
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN')"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out, captured
    assert "SAME team as the ambient credential" in captured.err, captured.err

    # (c) not planted by this tool.
    _store(scratch, org_id="org-throwaway", minted=False)
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN')"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out, captured
    assert "not a disposable target" in captured.err, captured.err


def test_run_puts_the_disposable_credential_in_force(clean_env, monkeypatch):
    """A child that leaves the checkout still resolves the disposable key AND the disposable endpoint."""
    _store(clean_env / ".tortoise", org_id="org-throwaway")
    probe = clean_env / "probe.json"
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_ambient_must_not_reach_the_child")
    monkeypatch.setenv("TORTOISE_MCP_API_KEY", "tt_ambient_must_not_reach_the_child")
    monkeypatch.setenv("TORTOISE_MCP_URL", "https://ambient.example.test/mcp/")
    child = (
        "import json, os, tempfile\n"
        "from tortoise import mcp_client\n"
        "os.chdir(tempfile.mkdtemp())\n"  # a child that leaves the checkout must not fall through
        "conn = mcp_client.resolve_connection()\n"
        f"open({str(probe)!r}, 'w').write(json.dumps({{\n"
        "    'key': conn.key, 'url': conn.url, 'declared': conn.declared,\n"
        "    'mcp_key': os.environ.get('TORTOISE_MCP_API_KEY'),\n"
        "    'mcp_url': os.environ.get('TORTOISE_MCP_URL')}))\n"
    )
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", child]) == 0

    payload = json.loads(probe.read_text())
    assert payload["key"] == "tt_scratch_key", payload
    assert payload["url"] == "https://scratch.example.test/mcp/", payload
    assert payload["declared"] is True, payload
    assert payload["mcp_key"] == "tt_scratch_key", payload
    assert payload["mcp_url"] == "https://scratch.example.test/mcp/", payload

