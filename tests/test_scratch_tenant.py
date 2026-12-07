"""`#15492` — a box's default environment must not be able to write a production tenant's memory.

The incident (`#15446`) was an ad-hoc capture probe, run outside pytest, that used the box's AMBIENT
credential and appended synthetic claims to the live tenant's graph. The fix is that the credential
is not ambient, so there is nothing to police. Three behaviours prove that end to end, each at the
coarsest grain that demonstrates it:

1. **The tenant's memory is only writable by a credential that carries `graphs:write`.** A box whose
   ambient credential is read-scoped cannot write — refused on the FIRST statement of the handler,
   by a scope that already existed. No new gate, nothing to bypass, and it is not content
   inspection (which `#15446` §2 established is the allowlist machinery the owner refuses).
2. **A production credential is not a disposable target.** `run` refuses when the store it would put
   in force carries the same team as the ambient credential — naming the tenant's own credential a
   "scratch target" is exactly how the fixtures got in.
3. **The disposable target is the credential in force under `run`.** The ambient names are removed,
   because a single exported key shadows `./.tortoise` (`mcp_client.resolve_connection` reads the
   environment first) — an inherited key that silently wins is the ambience this removes.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

from tools import scratch_tenant


def test_a_read_scoped_credential_cannot_write_the_tenants_memory(monkeypatch):
    """The re-provisioned box's state: the write is refused by the scope, not by a gate.

    `legacy_full_access` satisfies the scope check without a credential lookup, so this test needs
    no key, no DB and no network: it drives the real handler through the real app.
    """
    from fastapi.testclient import TestClient

    from tortoise.hosted_api import app, get_current_org_gated

    app.dependency_overrides[get_current_org_gated] = lambda: {
        "org_id": "org-15492-read-scoped", "key_id": "key-read-only",
        "scopes": ["graphs:read"], "legacy_full_access": False,
        "tier": "free", "max_points": 100000, "max_sessions": None,
    }
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/sessions",
                json={"session_id": "scratch-15492",
                      "conversation": [{"role": "user", "content": "Aldergate deploys to staging."}]})
    finally:
        app.dependency_overrides.pop(get_current_org_gated, None)

    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["error_code"] == "INSUFFICIENT_SCOPE"
    assert "graphs:write" in detail["message"]


def _scratch_store(path, *, org_id, minted=True):
    payload = {"api_key": "tt_scratch_key", "api_url": "https://api.example.test",
               "org_id": org_id, "org_name": f"agent-{org_id}"}
    if minted:
        payload["minted_by"] = scratch_tenant.MINT_MARKER
    path.write_text(json.dumps(payload))
    path.chmod(0o600)


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """A cwd with no store, and no ambient credential — each test sets only what it needs."""
    for name in (*scratch_tenant.AMBIENT_KEY_NAMES, *scratch_tenant.AMBIENT_URL_NAMES):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_run_refuses_a_store_that_is_not_a_disposable_target(clean_env, capsys):
    """Two triggers, one behaviour: the credential in `./.tortoise` is the tenant, or not ours.

    (a) the same team as the ambient credential — it IS the production credential;
    (b) no `minted_by` marker — a key nobody's tool planted, e.g. a copy of the box's own.
    """
    (clean_env / "home" / ".tortoise").mkdir(parents=True, exist_ok=True)
    _scratch_store(clean_env / "home" / ".tortoise" / "credentials.json", org_id="org-production")

    _scratch_store(clean_env / ".tortoise", org_id="org-production")
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN')"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out
    assert "not a disposable target" in captured.err

    _scratch_store(clean_env / ".tortoise", org_id="org-production", minted=False)
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN')"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out
    assert "was not planted by this tool" in captured.err


def test_run_puts_the_disposable_credential_in_force(clean_env):
    """The child inherits no ambient credential name, and resolves the scratch store instead."""
    _scratch_store(clean_env / ".tortoise", org_id="org-throwaway")
    child = (
        "import os, json\n"
        f"names = {list(scratch_tenant.AMBIENT_KEY_NAMES)} + {list(scratch_tenant.AMBIENT_URL_NAMES)}\n"
        "leaked = sorted(n for n in names if os.environ.get(n))\n"
        "from tortoise import mcp_client\n"
        "conn = mcp_client.resolve_connection()\n"
        "print(json.dumps({'leaked': leaked, 'key': conn.key, 'source': conn.source}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-m", "tools.scratch_tenant", "run", "--", sys.executable, "-c", child],
        cwd=clean_env, capture_output=True, text=True,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(clean_env / "home"),
             "PYTHONPATH": str(pathlib.Path(__file__).resolve().parents[1]),
             "TORTOISE_API_KEY": "tt_ambient_must_not_reach_the_child",
             "TORTOISE_MCP_API_KEY": "tt_ambient_must_not_reach_the_child"},
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["leaked"] == [], payload
    assert payload["key"] == "tt_scratch_key", payload
