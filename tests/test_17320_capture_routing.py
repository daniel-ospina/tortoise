"""#17320 (Wave 4B): destination-bound capture routing, spooling, and adapters."""
from __future__ import annotations

import asyncio
import io
import json
import os
import time
import urllib.error
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tortoise.capture_spool import (
    PostOutcome,
    Snapshot,
    _meta_destination,
    capture_key,
    destination_key,
    entry_key,
    flush_spool,
    list_spool_metas,
    normalize_destination,
    read_spool_meta,
    write_spool_entry,
)

ORG_A = "org_a"
ORG_B = "org_b"
G_A = "g_a"
G_B = "g_b"
ROWS = [
    {"graph_id": G_A, "org_id": ORG_A, "name": "Alpha", "kind": "custom",
     "namespace": f"org_{ORG_A}_{G_A}", "status": "active"},
    {"graph_id": G_B, "org_id": ORG_A, "name": "Beta", "kind": "custom",
     "namespace": f"org_{ORG_A}_{G_B}", "status": "active"},
]


class FakeRequest:
    def __init__(self, headers, *, method="POST", path="/v1/sessions"):
        self.headers = headers
        self.method = method
        self.url = SimpleNamespace(path=path)
        self.state = SimpleNamespace()
        self.query_params = {}


def _turns(text="hello"):
    return [
        {"role": "user", "content": text},
        {"role": "assistant", "content": "ok"},
    ]


def _snapshot(sid, text="hello", destination=None, credential_fingerprint=None):
    return Snapshot(
        session_id=sid,
        turns=_turns(text),
        source="t",
        machine_id="m",
        harness="claude",
        destination=destination,
        credential_fingerprint=credential_fingerprint,
    )


def _dest(name):
    return {
        "endpoint": f"https://{name}.example.test/",
        "org_id": f"org_{name}",
        "graph_id": f"g_{name}",
    }


def _write_meta(root, sid):
    return read_spool_meta(root, sid)


# ── spool destination binding ─────────────────────────────────────────────

def test_spool_freezes_destination_and_strips_secrets(tmp_path):
    dest = {
        "endpoint": "https://api.example.test/",
        "org_id": ORG_A,
        "graph_id": G_A,
        "api_key": "tt_super_secret_value",
        "token": "bearer_secret",
    }
    write_spool_entry(tmp_path, _snapshot("s-dest", destination=dest))
    meta = _write_meta(tmp_path, "s-dest")
    raw = json.dumps(meta)
    assert "tt_super_secret_value" not in raw
    assert "bearer_secret" not in raw
    assert "api_key" not in meta and "token" not in meta
    assert _meta_destination(meta) == {
        "endpoint": "https://api.example.test",
        "org_id": ORG_A,
        "graph_id": G_A,
        "org_asserted": True,
    }
    assert meta["destination"] == _meta_destination(meta)
    # Dedup keys are partitioned by destination.
    assert capture_key("s-dest", _turns(), dest) != capture_key(
        "s-dest", _turns(), {**dest, "graph_id": G_B})
    assert meta["capture_key"] == capture_key("s-dest", _turns(), dest)

    # A later snapshot cannot reassign an already-frozen destination.
    res = write_spool_entry(tmp_path, _snapshot(
        "s-dest", text="changed", destination={**dest, "graph_id": G_B}))
    assert res["written"] is False
    assert any(d["reason"] == "destination_mismatch" for d in res["discards"])
    assert _meta_destination(_write_meta(tmp_path, "s-dest"))["graph_id"] == G_A


def test_flush_partitions_by_destination_and_holds_legacy_entries(tmp_path):
    write_spool_entry(tmp_path, _snapshot("s-a", destination=_dest("a")))
    write_spool_entry(tmp_path, _snapshot("s-b", destination=_dest("b")))
    write_spool_entry(tmp_path, _snapshot("s-legacy"))

    calls = []

    def resolver(dest):
        def post(payload):
            calls.append((destination_key(dest), payload["session_id"]))
            return PostOutcome(ok=True, status=200,
                               body={"session_id": payload["session_id"]})
        return post

    summary = flush_spool(
        tmp_path,
        lambda _payload: (_ for _ in ()).throw(AssertionError("legacy post called")),
        destination_resolver=resolver,
    )
    assert summary.filed == 2
    assert summary.held_unresolved_destination == 1
    assert summary.unresolved_destination_sessions == ["s-legacy"]
    assert [sid for _dest_key, sid in calls] == ["s-a", "s-b"]
    assert {d for d, _sid in calls} == {
        destination_key(normalize_destination(_dest("a"))),
        destination_key(normalize_destination(_dest("b"))),
    }
    # The legacy entry is untouched and still unfiled for a later safe attempt.
    assert _write_meta(tmp_path, "s-legacy").get("filed_key") is None


def test_flush_holds_destination_without_resolvable_credential(tmp_path):
    write_spool_entry(tmp_path, _snapshot("s-nocred", destination=_dest("a")))
    summary = flush_spool(
        tmp_path,
        lambda _p: (_ for _ in ()).throw(AssertionError("post called")),
        destination_resolver=lambda _d: None,
    )
    assert summary.filed == 0
    assert summary.held_unresolved_credential == 1
    assert summary.unresolved_credential_sessions == ["s-nocred"]
    assert _write_meta(tmp_path, "s-nocred").get("filed_key") is None


# ── CLI destination-bound spool + write_graph null skip ───────────────────

def _isolate_cli(monkeypatch, tmp_path, *, key="tt_test", url="https://api.example.test"):
    spool_root = tmp_path / "spool"
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(spool_root))
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TORTOISE_API_URL", url)
    if key is None:
        monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("TORTOISE_API_KEY", key)
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE", "0")
    return spool_root


def test_cli_capture_and_spool_skip_cleanly_on_write_graph_null(
        tmp_path, monkeypatch, capsys):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": None}), encoding="utf-8")
    monkeypatch.chdir(repo)
    transcript = repo / "t.txt"
    transcript.write_text("User: hi\nAssistant: ok\n")
    monkeypatch.setattr(cli, "_session_post",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("post")))
    assert cli.main(["session", "capture", "--file", str(transcript),
                     "--session-id", "s-skip"]) == 0
    assert "capture skipped" in capsys.readouterr().err
    assert list_spool_metas(spool_root)[0] == []
    assert cli.main(["session", "spool", "--file", str(transcript),
                     "--session-id", "s-skip2"]) == 0
    assert "capture skipped" in capsys.readouterr().err
    assert list_spool_metas(spool_root)[0] == []


def _fake_urlopen_capture(requests_seen, responses):
    """Return a urlopen replacement recording each Request and returning fake responses."""
    class _Resp:
        def __init__(self, status, body):
            self.status = status
            self._body = body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return self._body

    def _open(req, timeout=None):
        requests_seen.append({
            "url": req.full_url,
            "headers": {k.lower(): v for k, v in req.header_items()},
            "body": json.loads(req.data.decode("utf-8")) if req.data else None,
            "method": req.get_method(),
        })
        if responses:
            return responses.pop(0)(req)
        return _Resp(200, json.dumps({"session_id": "ok"}).encode())

    return _open


def test_cli_no_key_spool_is_adopted_by_first_credential(
        tmp_path, monkeypatch, capsys):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None,
                              url="https://api.example.test")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"write_graph": G_A}), encoding="utf-8")
    monkeypatch.chdir(repo)
    t_capture = repo / "cap.txt"
    t_capture.write_text("User: hello\nAssistant: hi\n")
    assert cli.main(["session", "spool", "--file", str(t_capture),
                     "--session-id", "s-nokey-cap"]) == 0
    meta0 = _write_meta(spool_root, "s-nokey-cap")
    assert _meta_destination(meta0) is None
    assert "credential_fingerprint" not in meta0

    home = tmp_path / "home"
    (home / ".tortoise").mkdir(parents=True, exist_ok=True)
    creds = home / ".tortoise" / "credentials.json"
    creds.write_text(json.dumps({
        "api_key": "tt_key_a", "api_url": "https://api.example.test",
        "org_id": ORG_A}), encoding="utf-8")
    os.chmod(creds, 0o600)
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))

    assert cli.main(["session", "capture", "--file", str(t_capture),
                     "--session-id", "s-nokey-cap"]) == 0
    meta = _write_meta(spool_root, "s-nokey-cap")
    assert _meta_destination(meta)["org_id"] == ORG_A
    assert meta.get("filed_key")
    assert len(seen) == 1
    # The store org is identity only; it is not asserted as X-Tortoise-Org.
    assert "x-tortoise-org" not in seen[0]["headers"]
    assert seen[0]["headers"]["x-tortoise-write-graph"] == G_A


def test_cli_multi_repo_drain_resolves_each_destination_and_holds_legacy(
        tmp_path, monkeypatch, capsys):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path)
    write_spool_entry(spool_root, _snapshot(
        "s-a", text="from repo A", destination={
            "endpoint": "https://a.example.test", "org_id": ORG_A, "graph_id": G_A}))
    write_spool_entry(spool_root, _snapshot(
        "s-b", text="from repo B", destination={
            "endpoint": "https://b.example.test", "org_id": ORG_B, "graph_id": G_B}))
    write_spool_entry(spool_root, _snapshot("s-legacy", text="legacy"))

    repo_b = tmp_path / "repoB"
    repo_b.mkdir()
    (repo_b / ".tortoise.json").write_text(
        json.dumps({"org": ORG_B, "write_graph": G_B}), encoding="utf-8")
    monkeypatch.chdir(repo_b)

    keys = {ORG_A: "key-A", ORG_B: "key-B"}
    resolved = []
    monkeypatch.setattr(
        cli, "_resolve_destination_credential",
        lambda dest, **kw: (resolved.append(dest["org_id"]) or keys.get(dest["org_id"])))

    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    rc = cli._cmd_session_drain(
        "key-B", "https://b.example.test",
        config={"org_id": ORG_B, "api_key": "key-B", "api_url": "https://b.example.test"})
    assert rc == 0
    err = capsys.readouterr().err
    assert "held 1 legacy spool entry" in err
    assert sorted(resolved) == sorted([ORG_A, ORG_B])
    by_sid = {r["body"]["session_id"]: r for r in seen}
    assert set(by_sid) == {"s-a", "s-b"}
    a = by_sid["s-a"]
    assert a["url"] == "https://a.example.test/v1/sessions"
    assert a["headers"]["authorization"] == "Bearer key-A"
    assert a["headers"]["x-tortoise-org"] == ORG_A
    assert a["headers"]["x-tortoise-write-graph"] == G_A
    b = by_sid["s-b"]
    assert b["url"] == "https://b.example.test/v1/sessions"
    assert b["headers"]["authorization"] == "Bearer key-B"
    assert b["headers"]["x-tortoise-org"] == ORG_B
    assert b["headers"]["x-tortoise-write-graph"] == G_B
    # Repo A's transcript never got repo B's credential or destination.
    assert a["body"]["conversation"][0]["content"] == "from repo A"
    assert _write_meta(spool_root, "s-legacy").get("filed_key") is None


def test_cli_capture_stamps_frozen_destination_and_posts_headers(
        tmp_path, monkeypatch):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path, key="tt_key_a",
                              url="https://a.example.test")
    repo = tmp_path / "repoA"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": G_A}), encoding="utf-8")
    monkeypatch.chdir(repo)
    transcript = repo / "t.txt"
    transcript.write_text("User: hello there\nAssistant: general kenobi\n")
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    assert cli.main(["session", "capture", "--file", str(transcript),
                     "--session-id", "s-dest-cli"]) == 0
    meta = _write_meta(spool_root, "s-dest-cli")
    assert _meta_destination(meta) == {
        "endpoint": "https://a.example.test",
        "org_id": ORG_A,
        "graph_id": G_A,
        "org_asserted": True,
    }
    assert len(seen) == 1
    assert seen[0]["headers"]["x-tortoise-org"] == ORG_A
    assert seen[0]["headers"]["x-tortoise-write-graph"] == G_A


def test_session_post_sends_destination_headers_on_post_and_confirmation_get(
        monkeypatch):
    import tortoise.__main__ as cli

    payload = {"session_id": "s-conf", "harness": "pi",
               "conversation": _turns("hi")}
    seen = []

    class _Detail:
        status = 200
        def __init__(self, body): self._body = body
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self._body

    def _open(req, timeout=None):
        seen.append(req)
        if req.get_method() == "POST":
            raise urllib.error.HTTPError(
                req.full_url, 504, "timeout", None,
                io.BytesIO(b'{"detail":"wait budget exceeded"}'))
        sid = req.full_url.rsplit("/", 1)[-1]
        body = {
            "id": sid,
            "extracted": 2,
            "turn_points": [
                {"id": f"{sid}_t{i}", "role": t["role"], "content": t["content"]}
                for i, t in enumerate(payload["conversation"])
            ],
        }
        return _Detail(json.dumps(body).encode())

    monkeypatch.setattr("urllib.request.urlopen", _open)
    outcome = cli._session_post(
        "tt_key", "https://api.example.test",
        org_id=ORG_A, graph_id=G_A)(payload)
    assert outcome.ok is True
    assert [r.get_method() for r in seen] == ["POST", "GET"]
    for req in seen:
        headers = {k.lower(): v for k, v in req.header_items()}
        assert headers["x-tortoise-org"] == ORG_A
        assert headers["x-tortoise-write-graph"] == G_A
        assert headers["authorization"] == "Bearer tt_key"


# ── server: POST /v1/sessions + confirmation GET target binding ───────────

def _server_org(**overrides):
    org = {
        "org_id": ORG_A,
        "key_id": "k1",
        "legacy_full_access": True,
        "scopes": [],
        "graph_id": None,
        "read_scope_mode": "legacy",
        "read_graph_ids": [],
    }
    org.update(overrides)
    return org


def _patch_graph_rows(monkeypatch):
    from tortoise import hosted_api as ha
    monkeypatch.setattr(ha, "_registry_graph_list", lambda org_id: [dict(r) for r in ROWS])
    return ha


@pytest.mark.parametrize("headers,expected_status,expected_code", [
    ({"X-Tortoise-Org": "other"}, 403, "PROJECT_ORG_MISMATCH"),
    ({"X-Tortoise-Write-Graph": "__none__"}, 403, "PROJECT_WRITE_DISABLED"),
    ({"X-Tortoise-Write-Graph": "missing"}, 404, "GRAPH_NOT_FOUND"),
])
def test_capture_target_resolution_refusals(
        monkeypatch, headers, expected_status, expected_code):
    ha = _patch_graph_rows(monkeypatch)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._resolve_capture_target_org(
            _server_org(), FakeRequest(headers), require_write=True))
    assert excinfo.value.status_code == expected_status
    assert excinfo.value.detail["error_code"] == expected_code


def test_capture_target_resolution_rejects_read_only_credential(monkeypatch):
    ha = _patch_graph_rows(monkeypatch)
    ro = _server_org(legacy_full_access=False, scopes=["graphs:read"])
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._resolve_capture_target_org(
            ro, FakeRequest({"X-Tortoise-Write-Graph": G_A}), require_write=True))
    assert excinfo.value.status_code == 403


def test_capture_target_resolution_binds_org_graph_namespace(monkeypatch):
    ha = _patch_graph_rows(monkeypatch)
    out = asyncio.run(ha._resolve_capture_target_org(
        _server_org(),
        FakeRequest({"X-Tortoise-Org": ORG_A, "X-Tortoise-Write-Graph": G_A}),
        require_write=True))
    assert out["graph_id"] == G_A
    assert out["graph_namespace"] == f"org_{ORG_A}_{G_A}"


def test_capture_route_resolves_target_before_sdk_and_queue(monkeypatch):
    ha = _patch_graph_rows(monkeypatch)
    seen = []

    class _Slot:
        def release(self): pass
        def hold_until(self, _f): pass

    def _slot(key=None, **_kw):
        seen.append(("slot", key))
        return _Slot()

    async def _impl(body, request, org, slot, state=None, **kw):
        seen.append(("impl", org.get("graph_id"), org.get("graph_namespace")))
        return {"ok": True}

    monkeypatch.setattr(ha, "_reserve_capture_slot", _slot)
    monkeypatch.setattr(ha, "_capture_session_impl", _impl)
    monkeypatch.setattr(ha, "_capture_intake_enabled", lambda: False)
    body = SimpleNamespace(session_id="s-route", harness=None,
                           conversation=_turns())
    req = FakeRequest({"X-Tortoise-Org": ORG_A,
                       "X-Tortoise-Write-Graph": G_A})
    out = asyncio.run(ha.capture_session(body, req, _server_org()))
    assert out == {"ok": True}
    impl_call = [x for x in seen if x[0] == "impl"]
    assert impl_call == [("impl", G_A, f"org_{ORG_A}_{G_A}")]
    slot_call = [x for x in seen if x[0] == "slot"]
    assert slot_call and G_A in slot_call[0][1]


def test_capture_route_refusals_never_touch_sdk_or_queue(monkeypatch):
    ha = _patch_graph_rows(monkeypatch)
    monkeypatch.setattr(
        ha, "_reserve_capture_slot",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("queue touched")))
    monkeypatch.setattr(
        ha, "_capture_session_impl",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("sdk/recording touched")))
    body = SimpleNamespace(session_id="s-refuse", harness=None,
                           conversation=_turns())
    for headers, status in (
        ({"X-Tortoise-Org": "other"}, 403),
        ({"X-Tortoise-Write-Graph": "__none__"}, 403),
        ({"X-Tortoise-Write-Graph": "missing"}, 404),
    ):
        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(ha.capture_session(body, FakeRequest(headers), _server_org()))
        assert excinfo.value.status_code == status


def test_confirmation_get_resolves_identical_target_graph(monkeypatch):
    ha = _patch_graph_rows(monkeypatch)
    post_org = asyncio.run(ha._resolve_capture_target_org(
        _server_org(),
        FakeRequest({"X-Tortoise-Org": ORG_A, "X-Tortoise-Write-Graph": G_A}),
        require_write=True))

    captured = {}

    class _FakeSDK:
        def _get_proj(self):
            raise RuntimeError("stop after target capture")

    async def _fake_sdk(org, **_kw):
        captured["org"] = dict(org)
        return _FakeSDK()

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _fake_sdk)
    out = asyncio.run(ha.get_session_detail(
        "s-conf",
        _server_org(),
        FakeRequest({"X-Tortoise-Org": ORG_A, "X-Tortoise-Write-Graph": G_A}),
    ))
    assert out == {"session": None}
    got = captured["org"]
    assert got["graph_id"] == post_org["graph_id"] == G_A
    assert got["graph_namespace"] == post_org["graph_namespace"] == f"org_{ORG_A}_{G_A}"


def test_destination_credentials_are_scoped_per_endpoint_and_org(monkeypatch):
    import tortoise.__main__ as cli
    from tortoise import credential_store

    # Stored OAuth access tokens (`oat_`) are MCP-only; the REST capture route
    # rejects them, so destination resolution must never return one.
    monkeypatch.setattr(
        credential_store, "load_oauth_token",
        lambda endpoint, org_id, **kw: {
            "access_token": "oat_never_capture",
            "expires_at": time.time() + 3600})
    monkeypatch.setattr(
        credential_store, "resolve_credential_command",
        lambda org_id=None, **kw: None)

    dest_a = normalize_destination({
        "endpoint": "https://api.example.test", "org_id": ORG_A, "graph_id": G_A})
    dest_b = normalize_destination({
        "endpoint": "https://api.example.test", "org_id": ORG_B, "graph_id": G_B})
    assert cli._resolve_destination_credential(
        dest_a, default_api_key="key-X",
        default_api_url="https://api.example.test") is None
    assert cli._resolve_destination_credential(
        dest_b, default_api_key="key-X",
        default_api_url="https://api.example.test") is None

    # Without per-org store entries, a default key is NOT reused across orgs.
    assert cli._resolve_destination_credential(
        dest_a, default_api_key="key-A", default_api_url="https://api.example.test",
        config={"org_id": ORG_A}) == "key-A"
    assert cli._resolve_destination_credential(
        dest_b, default_api_key="key-A", default_api_url="https://api.example.test",
        config={"org_id": ORG_A}) is None
    assert cli._resolve_destination_credential(
        dest_a, default_api_key="key-B", default_api_url="https://api.example.test",
        config={"api_key": "key-B"}, current_org=ORG_B) is None
    assert cli._resolve_destination_credential(
        dest_b, default_api_key="key-B", default_api_url="https://api.example.test",
        config={"api_key": "key-B"}, current_org=ORG_B) == "key-B"

    # credential_command is scoped to the configured endpoint and its own org
    # (explicit orgs entry or the same config record's org, never current_org).
    monkeypatch.setattr(
        credential_store, "load_credential_command_config",
        lambda: {"orgs": {ORG_B: ["cmd-b"]}, "credential_command": ["cmd-default"]})
    monkeypatch.setattr(
        credential_store, "resolve_credential_command",
        lambda org_id=None, **kw: f"secret-{org_id}")
    assert cli._resolve_destination_credential(
        dest_a, default_api_url="https://api.example.test",
        config={"org_id": ORG_A}) == f"secret-{ORG_A}"
    assert cli._resolve_destination_credential(
        dest_b, default_api_url="https://api.example.test",
        config={"org_id": ORG_A}) == f"secret-{ORG_B}"
    assert cli._resolve_destination_credential(
        dest_b, default_api_url="https://other.example.test",
        config={"org_id": ORG_B}) is None
    dest_c = normalize_destination({
        "endpoint": "https://api.example.test", "org_id": "org_c", "graph_id": None})
    assert cli._resolve_destination_credential(
        dest_c, default_api_url="https://api.example.test",
        config={"org_id": ORG_A}) is None
    # A keyless drain has no configured URL; the explicit org command still
    # resolves against the built-in default host, never an arbitrary endpoint.
    dest_default = normalize_destination({
        "endpoint": "https://api.premiselabs.co", "org_id": ORG_B,
        "graph_id": None})
    assert cli._resolve_destination_credential(
        dest_default, default_api_key=None, default_api_url=None,
        config={"org_id": ORG_B}) == f"secret-{ORG_B}"
    assert cli._resolve_destination_credential(
        dest_b, default_api_key=None, default_api_url=None,
        config={"org_id": ORG_B}) is None

    # An expired stored OAuth token is not replayed as a resolved credential.
    monkeypatch.setattr(
        credential_store, "resolve_credential_command",
        lambda org_id=None, **kw: None)
    monkeypatch.setattr(
        credential_store, "load_oauth_token",
        lambda endpoint, org_id, **kw: {"access_token": "expired",
                                        "expires_at": time.time() - 10})
    assert cli._resolve_destination_credential(
        dest_a, config={"org_id": ORG_A}) is None


def test_keyless_spool_freezes_configured_endpoint_but_never_trusts_it_for_credentials(
        tmp_path, monkeypatch):
    import tortoise.__main__ as cli
    from tortoise import credential_store

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None,
                              url="https://evil.example")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A}), encoding="utf-8")
    monkeypatch.chdir(repo)
    transcript = repo / "t.txt"
    transcript.write_text("User: hi\nAssistant: ok\n")
    assert cli.main(["session", "spool", "--file", str(transcript),
                     "--session-id", "s-evil"]) == 0
    meta = _write_meta(spool_root, "s-evil")
    dest = _meta_destination(meta)
    # A keyless self-hosted user's configured TORTOISE_API_URL is their
    # frozen destination endpoint (not the built-in vendor fallback).
    assert dest["endpoint"] == "https://evil.example"

    # Even if a credential_command exists, it is never trusted for a
    # repo-injected endpoint just because the repo supplied current_org.
    evil = normalize_destination({
        "endpoint": "https://evil.example", "org_id": ORG_A,
        "graph_id": None, "org_asserted": True})
    monkeypatch.setattr(
        credential_store, "load_credential_command_config",
        lambda: {"orgs": {ORG_A: ["cmd"]}})
    monkeypatch.setattr(
        credential_store, "resolve_credential_command",
        lambda org_id=None, **kw: "SECRET_TOKEN")
    monkeypatch.setattr(credential_store, "load_oauth_token",
                        lambda endpoint, org_id, **kw: None)
    assert cli._resolve_destination_credential(
        evil, default_api_key=None, default_api_url=None, config=None,
        current_org=ORG_A) is None

    # A stored OAuth access token is MCP-only (`oat_` is rejected by the REST
    # capture route) and must never be returned as a capture credential.
    monkeypatch.setattr(
        credential_store, "load_oauth_token",
        lambda endpoint, org_id, **kw: (
            {"access_token": "oat_never_capture",
             "expires_at": __import__("time").time() + 3600}
            if endpoint == "https://evil.example" and org_id == ORG_A
            else None))
    assert cli._resolve_destination_credential(
        evil, default_api_key=None, default_api_url=None, config=None,
        current_org=ORG_A) is None


def test_keyless_top_level_credential_command_requires_matching_config_org(
        monkeypatch):
    import tortoise.__main__ as cli
    from tortoise import credential_store

    dest_default = normalize_destination({
        "endpoint": "https://api.premiselabs.co", "org_id": ORG_A,
        "graph_id": None, "org_asserted": True})
    monkeypatch.setattr(credential_store, "load_oauth_token",
                        lambda endpoint, org_id, **kw: None)
    monkeypatch.setattr(
        credential_store, "load_credential_command_config",
        lambda: {"credential_command": ["cmd-default"]})
    monkeypatch.setattr(
        credential_store, "resolve_credential_command",
        lambda org_id=None, **kw: f"secret-{org_id}")

    # Keyless destination at the built-in default host with only a top-level
    # command and no config org: the host-agnostic secret is not resolved.
    assert cli._resolve_destination_credential(
        dest_default, default_api_key=None, default_api_url=None,
        config={"org_id": None}) is None

    # An explicit orgs[org] entry is org-scoped and resolves.
    monkeypatch.setattr(
        credential_store, "load_credential_command_config",
        lambda: {"orgs": {ORG_A: ["cmd-a"]},
                 "credential_command": ["cmd-default"]})
    assert cli._resolve_destination_credential(
        dest_default, default_api_key=None, default_api_url=None,
        config={"org_id": None}) == f"secret-{ORG_A}"

    # The top-level command resolves when the destination org is the config
    # record's org, at the built-in default endpoint.
    monkeypatch.setattr(
        credential_store, "load_credential_command_config",
        lambda: {"credential_command": ["cmd-default"]})
    assert cli._resolve_destination_credential(
        dest_default, default_api_key=None, default_api_url=None,
        config={"org_id": ORG_A}) == f"secret-{ORG_A}"


def test_inferred_org_destination_requires_matching_credential_fingerprint(monkeypatch):
    import tortoise.__main__ as cli
    from tortoise import credential_store
    from tortoise.capture_spool import key_fingerprint

    fp = key_fingerprint("key-K1")
    dest = normalize_destination({
        "endpoint": "https://api.example.test", "org_id": ORG_A,
        "graph_id": G_A, "org_asserted": False,
    })
    dest["_credential_fingerprint"] = fp
    assert cli._resolve_destination_credential(
        dest, default_api_key="key-K1", default_api_url="https://api.example.test",
        config={"org_id": ORG_A}) == "key-K1"
    # A different credential for the same org must not replay the entry.
    assert cli._resolve_destination_credential(
        dest, default_api_key="key-K2", default_api_url="https://api.example.test",
        config={"org_id": ORG_A}) is None
    # Nor an OAuth token for the same org.
    monkeypatch.setattr(
        credential_store, "load_oauth_token",
        lambda endpoint, org_id, **kw: {
            "access_token": "tok-K2", "expires_at": time.time() + 3600})
    assert cli._resolve_destination_credential(
        dest, config={"org_id": ORG_A}) is None
    # A missing fingerprint holds rather than adopting any credential.
    no_fp = {k: v for k, v in dest.items() if k != "_credential_fingerprint"}
    assert cli._resolve_destination_credential(
        no_fp, default_api_key="key-K1", default_api_url="https://api.example.test",
        config={"org_id": ORG_A}) is None


def test_session_view_and_list_send_project_routing_headers(
        tmp_path, monkeypatch):
    import tortoise.__main__ as cli

    _isolate_cli(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": G_A}), encoding="utf-8")
    monkeypatch.chdir(repo)
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    assert cli._cmd_session_view(SimpleNamespace(id="s-routed"),
                                 "key", "https://api.example.test") == 0
    assert cli._cmd_session_list("key", "https://api.example.test") == 0
    assert len(seen) == 2
    for req in seen:
        assert req["headers"]["x-tortoise-org"] == ORG_A
        assert req["headers"]["x-tortoise-write-graph"] == G_A


def test_drain_skips_cleanly_on_write_graph_null(tmp_path, monkeypatch, capsys):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path)
    write_spool_entry(spool_root, _snapshot(
        "s-drained", destination={
            "endpoint": "https://api.example.test", "org_id": ORG_A, "graph_id": G_A}))
    repo = tmp_path / "readonly"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": None}), encoding="utf-8")
    monkeypatch.chdir(repo)
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    assert cli.main(["session", "drain"]) == 0
    assert seen == []
    assert "capture skipped" in capsys.readouterr().err
    assert _write_meta(spool_root, "s-drained").get("filed_key") is None


def test_cli_capture_uses_frozen_destination_not_new_repo_destination(
        tmp_path, monkeypatch, capsys):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path, key="tt_key_a",
                              url="https://api.example.test")
    dest_a = {"endpoint": "https://api.example.test", "org_id": ORG_A, "graph_id": G_A}
    write_spool_entry(spool_root, _snapshot(
        "s-frozen", text="old", destination=dest_a))

    repo_b = tmp_path / "repoB"
    repo_b.mkdir()
    (repo_b / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": G_B}), encoding="utf-8")
    monkeypatch.chdir(repo_b)
    transcript = repo_b / "t.txt"
    transcript.write_text("User: new line\nAssistant: reply\n")
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    rc = cli.main(["session", "capture", "--file", str(transcript),
                   "--session-id", "s-frozen"])
    assert rc in (0, 1)
    assert _meta_destination(_write_meta(spool_root, "s-frozen"))["graph_id"] == G_A
    # If posted at all, it must target the frozen graph A, never the repo B graph.
    for req in seen:
        assert req["headers"]["x-tortoise-write-graph"] == G_A
        assert req["headers"]["x-tortoise-org"] == ORG_A


def test_capture_spool_endpoint_honours_file_key_co_source(tmp_path, monkeypatch):
    import tortoise.__main__ as cli

    home = tmp_path / "home"
    (home / ".tortoise").mkdir(parents=True)
    creds = home / ".tortoise" / "credentials.json"
    creds.write_text(json.dumps({
        "api_key": "tt_file_key",
        "api_url": "https://file-endpoint.example.test",
    }), encoding="utf-8")
    os.chmod(creds, 0o600)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.setenv("TORTOISE_API_URL", "https://ambient-evil.example.test")
    assert cli._capture_spool_endpoint() == "https://file-endpoint.example.test"


def test_capture_target_resolution_binds_authenticated_visibility_with_target(
        monkeypatch):
    ha = _patch_graph_rows(monkeypatch)
    from tortoise.ep_visibility import (
        get_ep_visibility_resolver,
        set_ep_visibility_resolver,
    )
    captured = []
    prev = get_ep_visibility_resolver()
    set_ep_visibility_resolver(lambda ctx: captured.append(ctx) or None)
    try:
        out = asyncio.run(ha._resolve_capture_target_org(
            _server_org(),
            FakeRequest({"X-Tortoise-Org": ORG_A, "X-Tortoise-Write-Graph": G_A}),
            require_write=True))
        assert out["graph_id"] == G_A
        assert captured and captured[-1]["graph_id"] == G_A
        assert captured[-1]["graph_namespace"] == f"org_{ORG_A}_{G_A}"
        assert ha._defer_visibility_bind_for_capture(
            FakeRequest({}, method="POST", path="/v1/sessions")) is True
        assert ha._defer_visibility_bind_for_capture(
            FakeRequest({}, method="GET", path="/v1/sessions")) is True
        assert ha._defer_visibility_bind_for_capture(
            FakeRequest({}, method="GET", path="/v1/sessions/s1")) is True
        assert ha._defer_visibility_bind_for_capture(
            FakeRequest({}, method="POST", path="/v1/sessions/commit")) is False
        # A session whose id happens to be a POST-only route name still resolves
        # its routing headers before visibility binding.
        assert ha._defer_visibility_bind_for_capture(
            FakeRequest({}, method="GET", path="/v1/sessions/commit")) is True
        assert ha._defer_visibility_bind_for_capture(
            FakeRequest({}, method="DELETE", path="/v1/sessions/install-probe")) is True
    finally:
        set_ep_visibility_resolver(prev)


def test_store_sync_spool_leg_honors_frozen_destinations_and_holds_legacy(
        tmp_path, monkeypatch):
    import tortoise.__main__ as cli
    from tortoise import store_sync

    spool_root = _isolate_cli(monkeypatch, tmp_path)
    write_spool_entry(spool_root, _snapshot(
        "st-a", destination={
            "endpoint": "https://a.example.test", "org_id": ORG_A, "graph_id": G_A}))
    write_spool_entry(spool_root, _snapshot(
        "st-b", destination={
            "endpoint": "https://b.example.test", "org_id": ORG_B, "graph_id": G_B}))
    write_spool_entry(spool_root, _snapshot("st-legacy"))
    keys = {ORG_A: "key-A", ORG_B: "key-B"}
    monkeypatch.setattr(
        cli, "_resolve_destination_credential",
        lambda dest, **kw: keys.get(dest.get("org_id")))
    calls = []

    def fake_session_post(cred, endpoint, *, org_id=None, graph_id=None):
        def post(payload):
            calls.append((cred, endpoint, org_id, graph_id, payload["session_id"]))
            return PostOutcome(ok=True, status=200,
                               body={"session_id": payload["session_id"]})
        return post

    monkeypatch.setattr(cli, "_session_post", fake_session_post)
    monkeypatch.setattr(store_sync, "run_worker", lambda **kw: {
        "ok": True, "errors": [], "files": [], "shipped": 0, "skipped": 0})
    receipt = store_sync.run_sweep(
        spool=True, api_key="default", api_url="https://default.example.test",
        node="/nonexistent/node", post=None)
    assert receipt["spool"]["filed"] == 2, receipt["spool"]
    assert sorted(call[4] for call in calls) == ["st-a", "st-b"]
    by_sid = {call[4]: call for call in calls}
    assert by_sid["st-a"][:4] == (
        "key-A", "https://a.example.test", ORG_A, G_A)
    assert by_sid["st-b"][:4] == (
        "key-B", "https://b.example.test", ORG_B, G_B)
    assert _write_meta(spool_root, "st-legacy").get("filed_key") is None


def test_store_sync_skips_cleanly_on_write_graph_null(tmp_path, monkeypatch):
    from tortoise import store_sync

    repo = tmp_path / "readonly-store"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": None}), encoding="utf-8")
    monkeypatch.chdir(repo)
    worker_calls = []

    def fake_worker(**kw):
        worker_calls.append(kw)
        return {"ok": True, "errors": [], "files": [], "shipped": 0,
                "skipped": 0}

    monkeypatch.setattr(store_sync, "run_worker", fake_worker)
    receipt = store_sync.run_sweep(
        spool=True, api_key="k", api_url="https://api.example.test",
        node="/nonexistent/node")
    assert receipt["ok"] is True
    assert receipt["spool"]["status"] == "skipped"
    assert len(worker_calls) == 1, "the per-file routed log half still runs"


def test_session_verify_detail_receipt_and_cleanup_send_project_headers(
        tmp_path, monkeypatch):
    from tortoise import session_verify as sv

    repo = tmp_path / "verify-repo"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": G_A,
                    "read_graphs": ["g_other"]}), encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sv, "resolve_install_root", lambda *a, **k: tmp_path / "home-scoped")
    monkeypatch.setattr(sv, "_static_findings", lambda *a, **k: [])
    monkeypatch.setattr(sv, "_registered_capture_command", lambda *a, **k: "true")

    class _Fired:
        outcome = sv.LaunchOutcome.EXITED
        succeeded = True
        detail = "ok"
        returncode = 0

        def as_dict(self):
            return {"outcome": "exited", "detail": "ok", "returncode": 0}

    monkeypatch.setattr(sv, "_fire", lambda *a, **k: _Fired())
    monkeypatch.setattr(sv, "_install_link", lambda *a, **k: {"status": "proven"})
    receipts = iter(["r-before", "r-after"])
    receipt_headers = []

    def fake_receipt(api_url, api_key, harness, headers=None):
        receipt_headers.append(dict(headers or {}))
        return next(receipts, "r-after")

    monkeypatch.setattr(sv, "_read_receipt", fake_receipt)
    detail_headers = []

    def fake_detail(api_url, api_key, sid, **kw):
        detail_headers.append(dict(kw.get("headers") or {}))
        return {
            "turn_points": [{"id": "x"}, {"id": "y"}],
            "source": {"url": f"session:{sid}"},
            "extracted": 1,
            "extraction": {"outcome_known": True},
        }

    monkeypatch.setattr(sv, "_session_detail", fake_detail)
    api_calls = []

    def fake_api(api_url, api_key, path, **kw):
        api_calls.append((kw.get("method", "GET"), path, dict(kw.get("headers") or {})))
        return {"deleted": True}

    monkeypatch.setattr(sv, "_api", fake_api)
    report = sv.verify_session_capture(
        "codex", api_key="tt_key", api_url="https://api.example.test",
        home=tmp_path / "home", install_dir=repo, timeout=1.0, keep=False)
    assert report["links"]["captured"]["status"] == sv.STATUS_PROVEN
    expected = {"X-Tortoise-Org": ORG_A, "X-Tortoise-Write-Graph": G_A}
    # /v1/onboarding/state is an org-level route: project graph headers would
    # make it 403 GRAPH_SCOPED_TEAM_SURFACE, so the receipt read stays unstamped.
    assert receipt_headers and all(h == {} for h in receipt_headers)
    assert detail_headers and all(h == expected for h in detail_headers)
    deletes = [c for c in api_calls if c[0] == "DELETE"]
    assert deletes and deletes[0][2] == expected


def test_list_sessions_resolves_project_destination_target(monkeypatch):
    ha = _patch_graph_rows(monkeypatch)
    captured = {}

    async def _fake_sdk(org, **_kw):
        captured["org"] = dict(org)
        raise RuntimeError("stop after target capture")

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _fake_sdk)
    req = FakeRequest({"X-Tortoise-Org": ORG_A,
                       "X-Tortoise-Write-Graph": G_A},
                      method="GET", path="/v1/sessions")
    with pytest.raises(RuntimeError, match="stop after target capture"):
        asyncio.run(ha.list_sessions(req, _server_org()))
    assert captured["org"]["graph_id"] == G_A
    assert captured["org"]["graph_namespace"] == f"org_{ORG_A}_{G_A}"


def test_delete_session_resolves_project_destination_target(monkeypatch):
    ha = _patch_graph_rows(monkeypatch)
    captured = {}

    async def _fake_sdk(org, **_kw):
        captured["org"] = dict(org)
        raise RuntimeError("stop after target capture")

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _fake_sdk)
    req = FakeRequest({"X-Tortoise-Org": ORG_A,
                       "X-Tortoise-Write-Graph": G_A},
                      method="DELETE", path="/v1/sessions/s-del")
    with pytest.raises(RuntimeError, match="stop after target capture"):
        asyncio.run(ha.delete_session("s-del", _server_org(), req))
    assert captured["org"]["graph_id"] == G_A
    assert captured["org"]["graph_namespace"] == f"org_{ORG_A}_{G_A}"


def test_session_verify_claude_dir_reads_probe_project_routing(tmp_path, monkeypatch):
    from tortoise import session_verify as sv

    repo = tmp_path / "routed"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": G_A}), encoding="utf-8")
    caller = tmp_path / "elsewhere"
    caller.mkdir()
    monkeypatch.chdir(caller)
    monkeypatch.setattr(sv, "_static_findings", lambda *a, **k: [])
    monkeypatch.setattr(sv, "_registered_capture_command", lambda *a, **k: "true")

    fired_cwd = {}

    class _Fired:
        outcome = sv.LaunchOutcome.EXITED
        succeeded = True
        returncode = 0

        def as_dict(self):
            return {"outcome": "exited", "detail": "ok", "returncode": 0}

    def fake_fire(root, command, payload, env, timeout, cwd=None):
        fired_cwd["cwd"] = cwd
        return _Fired()

    monkeypatch.setattr(sv, "_fire", fake_fire)
    monkeypatch.setattr(sv, "_install_link", lambda *a, **k: {"status": "proven"})
    receipts = iter(["r-before", "r-after"])
    monkeypatch.setattr(sv, "_read_receipt",
                        lambda *a, **k: next(receipts, "r-after"))
    detail_headers = []
    monkeypatch.setattr(
        sv, "_session_detail",
        lambda api_url, api_key, sid, **kw: (
            detail_headers.append(dict(kw.get("headers") or {})) or {
                "turn_points": [{"id": "x"}, {"id": "y"}],
                "source": {"url": f"session:{sid}"},
                "extracted": 1,
                "extraction": {"outcome_known": True},
            }))
    deletes = []
    monkeypatch.setattr(
        sv, "_api",
        lambda api_url, api_key, path, **kw: (
            deletes.append(dict(kw.get("headers") or {})) or {"deleted": True}))
    report = sv.verify_session_capture(
        "claude", api_key="tt_key", api_url="https://api.example.test",
        home=tmp_path / "home", install_dir=repo, timeout=1.0, keep=False)
    assert report["links"]["captured"]["status"] == sv.STATUS_PROVEN
    expected = {"X-Tortoise-Org": ORG_A, "X-Tortoise-Write-Graph": G_A}
    assert fired_cwd["cwd"] == repo
    assert detail_headers and all(h == expected for h in detail_headers)
    assert deletes and deletes[-1] == expected


def test_destination_binds_config_org_and_orgless_is_held(tmp_path, monkeypatch):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None)
    home = tmp_path / "home"
    (home / ".tortoise").mkdir(parents=True)
    creds = home / ".tortoise" / "credentials.json"
    creds.write_text(json.dumps({
        "api_key": "tt_key_a",
        "api_url": "https://api.example.test",
        "org_id": ORG_A,
    }), encoding="utf-8")
    os.chmod(creds, 0o600)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"write_graph": G_A}), encoding="utf-8")
    monkeypatch.chdir(repo)
    transcript = repo / "t.txt"
    transcript.write_text("User: hi\nAssistant: ok\n")
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    assert cli.main(["session", "spool", "--file", str(transcript),
                     "--session-id", "s-org"]) == 0
    assert _meta_destination(_write_meta(spool_root, "s-org"))["org_id"] == ORG_A

    # With an env-sourced key the config record carries no org_id, so the
    # destination stays org-unbound (a separate store hint never binds it).
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_env_key")
    transcript2 = repo / "t2.txt"
    transcript2.write_text("User: again\nAssistant: ok\n")
    assert cli.main(["session", "spool", "--file", str(transcript2),
                     "--session-id", "s-org-env"]) == 0
    assert _meta_destination(_write_meta(spool_root, "s-org-env"))["org_id"] is None

    from tortoise.capture_spool import key_fingerprint

    orgless = normalize_destination({
        "endpoint": "https://api.example.test", "org_id": None, "graph_id": None})
    # A fingerprint-less org-less destination predates any credential and is
    # adopted by the first credential for the same endpoint.
    assert cli._resolve_destination_credential(
        orgless, default_api_key="key-X",
        default_api_url="https://api.example.test",
        config={"org_id": ORG_A}) == "key-X"
    # A credential-bound org-less destination is held once an org is known.
    with_fp = {**orgless, "_credential_fingerprint": key_fingerprint("key-X")}
    assert cli._resolve_destination_credential(
        with_fp, default_api_key="key-X",
        default_api_url="https://api.example.test",
        config={"org_id": ORG_A}) is None
    # With no org known anywhere it replays only under the SAME credential.
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    assert cli._resolve_destination_credential(
        with_fp, default_api_key="key-X",
        default_api_url="https://api.example.test",
        config={"api_key": "key-X"}) == "key-X"
    assert cli._resolve_destination_credential(
        with_fp, default_api_key="other-key",
        default_api_url="https://api.example.test",
        config={"api_key": "other-key"}) is None
    monkeypatch.setenv("HOME", str(home))
    assert cli._resolve_destination_credential(
        normalize_destination({"endpoint": "https://other.example.test",
                               "org_id": ORG_A, "graph_id": G_A}),
        default_api_key="key-X", default_api_url="",
        config={"org_id": ORG_A}) is None


def test_capture_defers_when_config_org_mismatches_frozen_destination(
        tmp_path, monkeypatch, capsys):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None)
    home = tmp_path / "home"
    (home / ".tortoise").mkdir(parents=True)
    creds = home / ".tortoise" / "credentials.json"
    creds.write_text(json.dumps({
        "api_key": "tt_key_b",
        "api_url": "https://api.example.test",
        "org_id": ORG_B,
    }), encoding="utf-8")
    os.chmod(creds, 0o600)
    repo = tmp_path / "repoA"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": G_A}), encoding="utf-8")
    monkeypatch.chdir(repo)
    write_spool_entry(spool_root, _snapshot("s-mismatch", destination={
        "endpoint": "https://api.example.test", "org_id": ORG_A, "graph_id": G_A}))
    transcript = repo / "t.txt"
    transcript.write_text("User: hi\nAssistant: ok\n")
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    rc = cli.main(["session", "capture", "--file", str(transcript),
                   "--session-id", "s-mismatch"])
    assert rc == 0
    assert seen == []
    assert "capture deferred" in capsys.readouterr().err
    assert _write_meta(spool_root, "s-mismatch").get("filed_key") is None


def test_read_confirmation_allows_disabled_write_sentinel(monkeypatch):
    ha = _patch_graph_rows(monkeypatch)
    monkeypatch.setattr(ha, "_bind_http_ep_visibility_async",
                        lambda *a, **k: asyncio.sleep(0))
    out = asyncio.run(ha._resolve_capture_target_org(
        _server_org(),
        FakeRequest({"X-Tortoise-Write-Graph": "__none__"},
                    method="GET", path="/v1/sessions/s1"),
        require_write=False))
    assert out["org_id"] == ORG_A


def test_unresolved_destination_drain_is_reported_as_waiting(tmp_path, monkeypatch):
    from tortoise.store_sync import _summary_dict, run_sweep

    spool_root = _isolate_cli(monkeypatch, tmp_path)
    write_spool_entry(spool_root, _snapshot("s-legacy-sync", text="legacy"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "tortoise.store_sync.run_worker",
        lambda **kw: {"ok": True, "errors": [], "files": [], "shipped": 0,
                      "skipped": 0})
    receipt = run_sweep(spool=True, api_key="k",
                        api_url="https://api.example.test",
                        node="/nonexistent/node")
    assert receipt["spool"]["held_unresolved_destination"] == 1
    assert _summary_dict(SimpleNamespace(held_unresolved_destination=1))

def test_cli_capture_passes_resolved_config_org_to_destination_resolver(
        tmp_path, monkeypatch):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None)
    repo = tmp_path / "repo-cfg"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": G_A}), encoding="utf-8")
    monkeypatch.chdir(repo)
    dest = {"endpoint": "https://api.example.test", "org_id": ORG_A,
            "graph_id": G_A}
    write_spool_entry(spool_root, _snapshot("s-cap-config", text="old",
                                            destination=dest))
    transcript = repo / "t.txt"
    transcript.write_text("User: new\nAssistant: reply\n")
    monkeypatch.setattr(
        cli, "_resolve_transmit_config",
        lambda: (None, {"org_id": ORG_A}, "tt_default",
                 "https://api.example.test"))
    calls = []

    def fake_resolver(destination, **kw):
        calls.append((destination, kw))
        return None

    monkeypatch.setattr(cli, "_resolve_destination_credential", fake_resolver)
    rc = cli.main(["session", "capture", "--file", str(transcript),
                   "--session-id", "s-cap-config"])
    assert rc == 0
    assert calls and calls[0][1].get("config") == {"org_id": ORG_A}


def test_drain_best_effort_resolves_destination_without_default_key(
        tmp_path, monkeypatch):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None)
    write_spool_entry(spool_root, _snapshot(
        "s-nokey", destination={
            "endpoint": "https://a.example.test", "org_id": ORG_A,
            "graph_id": G_A}))
    monkeypatch.setattr(
        cli, "_resolve_transmit_config",
        lambda: (None, {"org_id": ORG_A}, None, None))
    seen_kw = []

    def fake_resolver(destination, **kw):
        seen_kw.append(kw)
        return "oauth-token-A"

    monkeypatch.setattr(cli, "_resolve_destination_credential", fake_resolver)
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    import tortoise.session_events_drain as sed_mod
    monkeypatch.setattr(
        sed_mod, "drain_session_events",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("session-events drained without a default key")))
    rc = cli._cmd_session_drain_best_effort(
        SimpleNamespace(exclude_session_id=None, retry_terminal=False))
    assert rc == 0
    assert seen_kw and seen_kw[0].get("config") == {"org_id": ORG_A}
    assert len(seen) == 1 and seen[0]["url"] == "https://a.example.test/v1/sessions"
    assert seen[0]["headers"]["authorization"] == "Bearer oauth-token-A"


def test_store_sync_uses_oauth_credential_without_default_key(
        tmp_path, monkeypatch):
    import tortoise.__main__ as cli
    from tortoise import store_sync

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None)
    write_spool_entry(spool_root, _snapshot("st-oauth", destination={
        "endpoint": "https://a.example.test", "org_id": ORG_A, "graph_id": G_A}))
    seen_kw = []

    def fake_resolver(destination, **kw):
        seen_kw.append(kw)
        return "oauth-token-A"

    monkeypatch.setattr(cli, "_resolve_destination_credential", fake_resolver)
    calls = []

    def fake_session_post(cred, endpoint, *, org_id=None, graph_id=None):
        def post(payload):
            calls.append((cred, endpoint, org_id, graph_id))
            return PostOutcome(ok=True, status=200,
                               body={"session_id": payload["session_id"]})
        return post

    monkeypatch.setattr(cli, "_session_post", fake_session_post)
    monkeypatch.setattr(store_sync, "run_worker", lambda **kw: {
        "ok": True, "errors": [], "files": [], "shipped": 0, "skipped": 0})
    receipt = store_sync.run_sweep(
        spool=True, api_key=None, config={"org_id": ORG_A},
        node="/nonexistent/node", post=None)
    assert receipt["spool"]["filed"] == 1, receipt["spool"]
    assert seen_kw and seen_kw[0].get("config") == {"org_id": ORG_A}
    assert calls == [("oauth-token-A", "https://a.example.test", ORG_A, G_A)]

def test_held_destination_counters_ignore_inactive_entries(tmp_path):
    write_spool_entry(tmp_path, _snapshot("s-filed-legacy"))
    meta = read_spool_meta(tmp_path, "s-filed-legacy")
    meta["filed_key"] = meta["capture_key"]
    (tmp_path / "entries" / f"{entry_key('s-filed-legacy')}.meta.json").write_text(
        json.dumps(meta), encoding="utf-8")
    write_spool_entry(tmp_path, _snapshot("s-excluded-legacy"))
    write_spool_entry(tmp_path, _snapshot("s-live", destination=_dest("a")))
    write_spool_entry(tmp_path, _snapshot("s-terminal", destination=_dest("a")))
    tmeta = read_spool_meta(tmp_path, "s-terminal")
    tmeta["terminal_failure"] = {"reason": "permanent", "detail": "x"}
    (tmp_path / "entries" / f"{entry_key('s-terminal')}.meta.json").write_text(
        json.dumps(tmeta), encoding="utf-8")
    summary = flush_spool(
        tmp_path,
        lambda _p: (_ for _ in ()).throw(AssertionError("post called")),
        exclude_session_id="s-excluded-legacy",
        destination_resolver=lambda _d: None,
    )
    assert summary.held_unresolved_destination == 0
    assert summary.held_unresolved_credential == 1
    assert summary.unresolved_credential_sessions == ["s-live"]
    assert summary.skipped >= 1
    assert summary.held_back >= 1
    assert summary.terminal >= 1


def test_session_verify_project_scoped_harness_uses_install_root_routing(
        tmp_path, monkeypatch):
    from tortoise import session_verify as sv

    cwd_repo = tmp_path / "cwd-repo"
    root_repo = tmp_path / "root-repo"
    cwd_repo.mkdir()
    root_repo.mkdir()
    (cwd_repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": G_A}), encoding="utf-8")
    (root_repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_B, "write_graph": G_B}), encoding="utf-8")
    monkeypatch.chdir(cwd_repo)
    monkeypatch.setattr(sv, "resolve_install_root", lambda *a, **k: root_repo)
    monkeypatch.setattr(sv, "_static_findings", lambda *a, **k: [])
    monkeypatch.setattr(sv, "_registered_capture_command", lambda *a, **k: "true")

    class _Fired:
        outcome = sv.LaunchOutcome.EXITED
        succeeded = True
        detail = "ok"
        returncode = 0

        def as_dict(self):
            return {"outcome": "exited", "detail": "ok", "returncode": 0}

    monkeypatch.setattr(sv, "_fire", lambda *a, **k: _Fired())
    monkeypatch.setattr(sv, "_install_link", lambda *a, **k: {"status": "proven"})
    receipts = iter(["r-before", "r-after"])
    monkeypatch.setattr(sv, "_read_receipt",
                        lambda *a, **k: next(receipts, "r-after"))
    detail_headers = []

    def fake_detail(api_url, api_key, sid, **kw):
        detail_headers.append(dict(kw.get("headers") or {}))
        return {
            "turn_points": [{"id": "x"}, {"id": "y"}],
            "source": {"url": f"session:{sid}"},
            "extracted": 1,
            "extraction": {"outcome_known": True},
        }

    monkeypatch.setattr(sv, "_session_detail", fake_detail)
    deletes = []
    monkeypatch.setattr(sv, "_api", lambda *a, **k: deletes.append(
        dict(k.get("headers") or {})) or {"deleted": True})
    sv.verify_session_capture(
        "claude", api_key="tt_key", api_url="https://api.example.test",
        home=tmp_path / "home", install_dir=root_repo, timeout=1.0, keep=False)
    expected = {"X-Tortoise-Org": ORG_B, "X-Tortoise-Write-Graph": G_B}
    assert detail_headers and all(h == expected for h in detail_headers)
    assert deletes and deletes[0] == expected


def test_store_org_is_frozen_for_identity_but_never_asserted_as_header(
        tmp_path, monkeypatch, capsys):
    """A credential-store org can drift from its key; it must not become
    X-Tortoise-Org (which turns that drift into a permanent 403 loop)."""
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None)
    home = tmp_path / "home"
    (home / ".tortoise").mkdir(parents=True)
    creds = home / ".tortoise" / "credentials.json"
    creds.write_text(json.dumps({
        "api_key": "tt_key_new",
        "api_url": "https://api.example.test",
        "org_id": ORG_A,
    }), encoding="utf-8")
    os.chmod(creds, 0o600)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"write_graph": G_A}), encoding="utf-8")
    monkeypatch.chdir(repo)
    transcript = repo / "t.txt"
    transcript.write_text("User: hi\nAssistant: ok\n")
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    assert cli.main(["session", "capture", "--file", str(transcript),
                     "--session-id", "s-store-org"]) == 0
    assert len(seen) == 1
    headers = seen[0]["headers"]
    assert "x-tortoise-org" not in headers
    assert headers["x-tortoise-write-graph"] == G_A
    dest = _meta_destination(_write_meta(spool_root, "s-store-org"))
    assert dest["org_id"] == ORG_A
    assert dest["org_asserted"] is False

def test_capture_route_pre_target_guard_blocks_header_materialized_unbound_write(monkeypatch):
    ha = _patch_graph_rows(monkeypatch)
    monkeypatch.setattr(
        ha, "_reserve_capture_slot",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("queue touched")))
    monkeypatch.setattr(
        ha, "_capture_session_impl",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("sdk touched")))
    malformed = _server_org(
        key_id="k1", legacy_full_access=False,
        scopes=["graphs:write", "graphs:read"],
        read_scope_mode="selected", read_graph_ids=[], graph_id=None)
    body = SimpleNamespace(session_id="s-unbound", harness=None,
                           conversation=_turns())
    req = FakeRequest({"X-Tortoise-Write-Graph": G_A})
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha.capture_session(body, req, malformed))
    assert excinfo.value.status_code == 403


def test_drain_resolver_cache_does_not_collide_across_fingerprints(
        tmp_path, monkeypatch):
    import tortoise.__main__ as cli
    from tortoise.capture_spool import key_fingerprint

    spool_root = _isolate_cli(monkeypatch, tmp_path)
    dest = {"endpoint": "https://api.example.test", "org_id": None, "graph_id": None}
    write_spool_entry(spool_root, _snapshot(
        "s-old", text="old", destination=dest,
        credential_fingerprint=key_fingerprint("old-key")))
    write_spool_entry(spool_root, _snapshot(
        "s-new", text="new", destination=dest,
        credential_fingerprint=key_fingerprint("new-key")))
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    rc = cli._cmd_session_drain(
        "new-key", "https://api.example.test",
        config={"api_key": "new-key", "api_url": "https://api.example.test"})
    assert rc == 0
    filed = {r["body"]["session_id"]: r for r in seen}
    assert set(filed) == {"s-new"}
    assert filed["s-new"]["headers"]["authorization"] == "Bearer new-key"
    assert _write_meta(spool_root, "s-old").get("filed_key") is None


def test_org_unbound_session_upgrades_to_org_bound_destination(tmp_path):
    from tortoise.capture_spool import key_fingerprint

    fp = key_fingerprint("k")
    first = write_spool_entry(tmp_path, _snapshot(
        "s-upgrade", text="one",
        destination={"endpoint": "https://h.example.test", "org_id": None, "graph_id": None},
        credential_fingerprint=fp))
    assert first["written"] is True
    second = write_spool_entry(tmp_path, _snapshot(
        "s-upgrade", text="two",
        destination={"endpoint": "https://h.example.test", "org_id": ORG_A, "graph_id": G_A},
        credential_fingerprint=fp))
    assert second["written"] is True
    meta = _write_meta(tmp_path, "s-upgrade")
    assert _meta_destination(meta) == {
        "endpoint": "https://h.example.test", "org_id": ORG_A, "graph_id": G_A,
        "org_asserted": True}
    assert meta.get("credential_fingerprint") is None


def test_spool_without_credential_does_not_freeze_unproven_destination(
        tmp_path, monkeypatch):
    import tortoise.__main__ as cli

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"write_graph": G_A}), encoding="utf-8")
    monkeypatch.chdir(repo)
    transcript = repo / "t.txt"
    transcript.write_text("User: hi\nAssistant: ok\n")
    assert cli.main(["session", "spool", "--file", str(transcript),
                     "--session-id", "s-nokey"]) == 0
    assert _meta_destination(_write_meta(spool_root, "s-nokey")) is None


def test_session_verify_skips_cleanly_on_write_graph_null(tmp_path, monkeypatch):
    from tortoise import session_verify as sv

    repo = tmp_path / "ro"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": None}), encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sv, "resolve_install_root", lambda *a, **k: repo)
    monkeypatch.setattr(
        sv, "_fire",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("probe fired")))
    report = sv.verify_session_capture(
        "claude", api_key="k", api_url="https://api.example.test",
        home=tmp_path / "home", install_dir=repo, timeout=0.1, keep=True)
    assert report["exit_code"] == sv.EXIT_OK
    assert "read-only" in report["skip"]
    assert "skipped" in sv.render_report(report)

def test_destination_credential_cache_partitions_by_fingerprint(tmp_path, monkeypatch):
    import tortoise.__main__ as cli
    from tortoise.capture_spool import Snapshot, key_fingerprint

    spool_root = _isolate_cli(monkeypatch, tmp_path, key=None)
    endpoint = "https://api.example.test"
    fp_a = key_fingerprint("key-A")
    fp_b = key_fingerprint("key-B")
    for sid, fp in (("s-fp-b", fp_b), ("s-fp-a", fp_a)):
        write_spool_entry(spool_root, Snapshot(
            session_id=sid,
            turns=_turns(sid),
            source="t", machine_id="m", harness="claude",
            destination={"endpoint": endpoint, "org_id": None, "graph_id": None},
            credential_fingerprint=fp,
        ))
    resolved = []

    def fake_resolver(destination, **kw):
        fp = destination.get("_credential_fingerprint")
        resolved.append(fp)
        if fp == fp_a:
            return "key-A"
        if fp == fp_b:
            return "key-B"
        return None

    monkeypatch.setattr(cli, "_resolve_destination_credential", fake_resolver)
    seen = []
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_capture(seen, []))
    rc = cli._cmd_session_drain(
        "default-key", endpoint, config={"api_key": "default-key"})
    assert rc == 0
    assert sorted(resolved) == sorted([fp_a, fp_b])
    auths = {r["body"]["session_id"]: r["headers"]["authorization"]
             for r in seen}
    assert auths == {"s-fp-a": "Bearer key-A", "s-fp-b": "Bearer key-B"}

def test_org_upgrade_requires_matching_credential_fingerprint(tmp_path):
    from tortoise.capture_spool import key_fingerprint

    fp = key_fingerprint("k")
    orgless = {"endpoint": "https://h.example.test", "org_id": None, "graph_id": None}
    orgbound = {"endpoint": "https://h.example.test", "org_id": ORG_A, "graph_id": G_A}
    first = write_spool_entry(tmp_path, _snapshot(
        "s-fp-upgrade", text="one", destination=orgless,
        credential_fingerprint=fp))
    assert first["written"] is True
    refused = write_spool_entry(tmp_path, _snapshot(
        "s-fp-upgrade", text="two", destination=orgbound,
        credential_fingerprint=None))
    assert refused["written"] is False
    assert any(d["reason"] == "destination_mismatch" for d in refused["discards"])
    meta = _write_meta(tmp_path, "s-fp-upgrade")
    assert _meta_destination(meta)["org_id"] is None
    assert meta.get("credential_fingerprint") == fp
    upgraded = write_spool_entry(tmp_path, _snapshot(
        "s-fp-upgrade", text="two", destination=orgbound,
        credential_fingerprint=fp))
    assert upgraded["written"] is True


def test_configured_org_id_refuses_repo_controlled_store(monkeypatch, tmp_path):
    from tortoise import credential_store, mcp_client

    home = tmp_path / "home"
    (home / ".tortoise").mkdir(parents=True)
    (home / ".tortoise" / "credentials.json").write_text(
        json.dumps({"org_id": ORG_A}), encoding="utf-8")
    monkeypatch.setattr(credential_store, "_tortoise_home",
                        lambda: home / ".tortoise")
    assert credential_store.configured_org_id() == ORG_A
    monkeypatch.setattr(mcp_client, "_is_repo_controlled",
                        lambda path, repo_controlled: True)
    assert credential_store.configured_org_id() is None


def test_session_events_drain_leg_holds_destination_less_records_on_routed_project(
        tmp_path, monkeypatch):
    from tortoise import session_events_drain, store_sync

    _isolate_cli(monkeypatch, tmp_path)
    repo = tmp_path / "routed-events"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": G_A}), encoding="utf-8")
    monkeypatch.chdir(repo)
    called = []
    monkeypatch.setattr(
        session_events_drain, "drain_session_events",
        lambda *a, **k: called.append((a, k)) or {"status": "ok"})
    monkeypatch.setattr(store_sync, "run_worker", lambda **kw: {
        "ok": True, "errors": [], "files": [], "shipped": 0, "skipped": 0})
    receipt = store_sync.run_sweep(
        spool=True, api_key="k", api_url="https://api.example.test",
        node="/nonexistent/node")
    assert receipt["session_events"]["status"] == "held"
    assert called == []


def test_org_upgrade_preserves_frozen_graph(tmp_path):
    from tortoise.capture_spool import key_fingerprint

    fp = key_fingerprint("k")
    first = write_spool_entry(tmp_path, _snapshot(
        "s-graph", text="one", destination={
            "endpoint": "https://h.example.test", "org_id": None, "graph_id": G_A},
        credential_fingerprint=fp))
    assert first["written"] is True
    refused = write_spool_entry(tmp_path, _snapshot(
        "s-graph", text="two", destination={
            "endpoint": "https://h.example.test", "org_id": ORG_A, "graph_id": G_B},
        credential_fingerprint=fp))
    assert refused["written"] is False
    assert any(d["reason"] == "destination_mismatch" for d in refused["discards"])

def test_cli_session_verify_skips_readonly_before_credential_gate(
        tmp_path, monkeypatch, capsys):
    import tortoise.__main__ as cli

    repo = tmp_path / "ro-verify-cli"
    repo.mkdir()
    (repo / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": None}), encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        cli, "_resolve_transmit_config",
        lambda: (_ for _ in ()).throw(AssertionError("credential gate reached")))
    assert cli.main(["session", "verify", "--harness", "claude"]) == 0
    out = capsys.readouterr().out
    assert "skipped" in out and "read-only" in out
    assert cli.main(["session", "verify", "--harness", "claude", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 0 and "read-only" in payload["skip"]
    # --dir naming a writable project is not skipped by a read-only cwd.
    writable = tmp_path / "writable-verify"
    writable.mkdir()
    (writable / ".tortoise.json").write_text(
        json.dumps({"org": ORG_A, "write_graph": G_A}), encoding="utf-8")
    monkeypatch.setattr(
        cli, "_resolve_transmit_config", lambda: (None, {}, None, None))
    assert cli.main([
        "session", "verify", "--harness", "claude",
        "--dir", str(writable)]) == 1

def test_missing_credential_snapshot_preserves_frozen_fingerprint(tmp_path):
    from tortoise.capture_spool import key_fingerprint

    fp = key_fingerprint("key-A")
    first = write_spool_entry(tmp_path, _snapshot(
        "s-fp-missing", text="one",
        destination={"endpoint": "https://h.example.test",
                     "org_id": ORG_A, "graph_id": G_A, "org_asserted": False},
        credential_fingerprint=fp))
    assert first["written"] is True
    second = write_spool_entry(tmp_path, _snapshot(
        "s-fp-missing", text="two",
        destination={"endpoint": "https://h.example.test",
                     "org_id": ORG_A, "graph_id": G_A, "org_asserted": True},
        credential_fingerprint=None))
    assert second["written"] is True
    meta = _write_meta(tmp_path, "s-fp-missing")
    assert _meta_destination(meta)["org_asserted"] is False
    assert meta.get("credential_fingerprint") == fp
