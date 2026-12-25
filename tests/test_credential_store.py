"""Behavior tests for OAuth storage, refresh locking, credential_command, trust (#17315)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import tortoise.credential_store as cs


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    cs._WARNED_READABLE_STORES.clear()
    cs._WARNED_TRACKED_STORES.clear()
    cs._WARNED_STORE_ISSUES.clear()
    cs._WARNED_BACKEND_ERRORS.clear()
    cs._WARNED_PLAINTEXT_FALLBACK = False
    cs._CREDENTIAL_COMMAND_CACHE.clear()
    yield home
    cs._CREDENTIAL_COMMAND_CACHE.clear()


def _no_keychain(monkeypatch):
    monkeypatch.setattr(cs, "detect_keychain_backend", lambda: None)


def _write_script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _write_config(home: Path, payload: object, mode: int = 0o600) -> Path:
    path = home / ".tortoise" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(mode)
    return path


def _git_track(repo: Path, path: Path) -> None:
    if not shutil.which("git"):
        pytest.skip("git not available")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    rel = path.relative_to(repo)
    subprocess.run(
        ["git", "-C", str(repo), "add", str(rel)], check=True, capture_output=True
    )


# ---------------------------------------------------------------------------
# OAuth plaintext store
# ---------------------------------------------------------------------------


def test_plaintext_oauth_store_separate_from_credentials_json_and_crud(
    _isolated_home, monkeypatch, capsys
):
    home = _isolated_home
    _no_keychain(monkeypatch)
    credentials = home / ".tortoise" / "credentials.json"
    credentials.parent.mkdir(parents=True, exist_ok=True)
    credentials.write_text('{"api_key":"keep-me"}', encoding="utf-8")

    rec = cs.save_oauth_token(
        "https://API.PremiseLabs.co/",
        "org-a",
        "acc-a",
        "ref-a",
        org_name="Org A",
        client_id="client-1",
        expires_at=1234.5,
    )
    assert rec["api_url"] == "https://api.premiselabs.co"
    assert "OS keychain unavailable" in capsys.readouterr().err
    cs.save_oauth_token("https://api.premiselabs.co", "org-b", "acc-b", "ref-b")
    assert capsys.readouterr().err == ""  # one-time fallback warning

    store = home / ".tortoise" / "oauth.json"
    assert store.is_file()
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    data = json.loads(store.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert "https://api.premiselabs.co|org-a" in data["entries"]
    assert json.loads(credentials.read_text(encoding="utf-8")) == {"api_key": "keep-me"}

    loaded = cs.load_oauth_token("https://api.premiselabs.co/", "org-a")
    assert loaded["access_token"] == "acc-a"
    assert loaded["refresh_token"] == "ref-a"
    assert loaded["org_name"] == "Org A"
    assert loaded["client_id"] == "client-1"
    assert loaded["expires_at"] == 1234.5

    listed = cs.list_oauth_orgs()
    assert [item["org_id"] for item in listed] == ["org-a", "org-b"]
    assert all("access_token" not in item and "refresh_token" not in item for item in listed)
    assert [item["org_id"] for item in cs.list_oauth_orgs("https://api.premiselabs.co")] == [
        "org-a",
        "org-b",
    ]

    assert cs.delete_oauth_token("https://api.premiselabs.co", "org-a") is True
    assert cs.load_oauth_token("https://api.premiselabs.co", "org-a") is None
    assert cs.delete_oauth_token("https://api.premiselabs.co", "org-a") is False
    assert cs.load_oauth_token("https://api.premiselabs.co", "org-b")["access_token"] == "acc-b"


def test_plaintext_refused_when_disabled_and_symlink_store_refused(
    _isolated_home, monkeypatch, capsys
):
    home = _isolated_home
    _no_keychain(monkeypatch)
    with pytest.raises(cs.CredentialStoreUnavailable):
        cs.save_oauth_token(
            "https://api.premiselabs.co", "org-a", "acc", allow_plaintext_fallback=False
        )
    assert cs.load_oauth_token(
        "https://api.premiselabs.co", "org-a", allow_plaintext_fallback=False
    ) is None

    target = home / "target.json"
    target.write_text('{"version":1,"entries":{}}', encoding="utf-8")
    store = home / ".tortoise" / "oauth.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.symlink_to(target)
    capsys.readouterr()
    assert cs.load_oauth_token("https://api.premiselabs.co", "org-a") is None
    assert "symlink" in capsys.readouterr().err
    with pytest.raises(cs.CredentialStoreError):
        cs.save_oauth_token("https://api.premiselabs.co", "org-a", "acc")
    assert json.loads(target.read_text(encoding="utf-8"))["entries"] == {}


def test_git_tracked_oauth_store_refused(_isolated_home, monkeypatch):
    home = _isolated_home
    _no_keychain(monkeypatch)
    store = home / ".tortoise" / "oauth.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": {
                    "https://api.premiselabs.co|org-a": {
                        "api_url": "https://api.premiselabs.co",
                        "org_id": "org-a",
                        "access_token": "committed-token",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    store.chmod(0o600)
    _git_track(home, store)
    assert cs.load_oauth_token("https://api.premiselabs.co", "org-a") is None
    with pytest.raises(cs.CredentialStoreError):
        cs.save_oauth_token("https://api.premiselabs.co", "org-a", "acc")


# ---------------------------------------------------------------------------
# Keychain backends
# ---------------------------------------------------------------------------


def test_macos_security_backend_save_load_delete(_isolated_home, tmp_path, monkeypatch):
    fake_store = tmp_path / "kc-store.json"
    envdump = tmp_path / "kc-env.json"
    fakebin = tmp_path / "fakebin"
    script = """
import json, os, sys
store = __STORE__
envdump = __ENVDUMP__
args = sys.argv[1:]
op = args[0]
def load():
    try:
        with open(store, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}
def save(data):
    with open(store, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
if op == "find-generic-password":
    key = args[args.index("-s") + 1] + "|" + args[args.index("-a") + 1]
    value = load().get(key)
    if value is None:
        sys.exit(44)
    sys.stdout.write(value + "\\n")
elif op == "add-generic-password":
    assert "-U" in args
    with open(envdump, "w", encoding="utf-8") as fh:
        json.dump(sorted(os.environ), fh)
    key = args[args.index("-s") + 1] + "|" + args[args.index("-a") + 1]
    value = args[args.index("-w") + 1]
    data = load()
    data[key] = value
    save(data)
elif op == "delete-generic-password":
    key = args[args.index("-s") + 1] + "|" + args[args.index("-a") + 1]
    data = load()
    if key not in data:
        sys.exit(44)
    data.pop(key)
    save(data)
else:
    sys.exit(2)
""".replace("__STORE__", repr(str(fake_store))).replace(
        "__ENVDUMP__", repr(str(envdump))
    )
    _write_script(fakebin / "security", script)
    monkeypatch.setenv("PATH", str(fakebin))
    monkeypatch.setenv("TORTOISE_API_KEY", "must-not-leak")
    monkeypatch.setenv("GIT_DIR", "/evil/git")
    with monkeypatch.context() as m:
        m.setattr(cs.sys, "platform", "darwin")
        assert cs.detect_keychain_backend() == "macos-security"

    cs.save_oauth_token(
        "https://api.premiselabs.co", "org-a", "acc-mac", "ref-mac",
        backend="macos-security",
    )
    child_env = json.loads(envdump.read_text(encoding="utf-8"))
    assert "HOME" in child_env and "PATH" in child_env
    assert "TORTOISE_API_KEY" not in child_env and "GIT_DIR" not in child_env
    loaded = cs.load_oauth_token(
        "https://api.premiselabs.co", "org-a", backend="macos-security"
    )
    assert loaded["access_token"] == "acc-mac"
    assert loaded["refresh_token"] == "ref-mac"
    assert not (_isolated_home / ".tortoise" / "oauth.json").exists()
    assert cs.delete_oauth_token(
        "https://api.premiselabs.co", "org-a", backend="macos-security"
    ) is True
    assert cs.load_oauth_token(
        "https://api.premiselabs.co", "org-a", backend="macos-security"
    ) is None


def test_secret_tool_backend_uses_stdin_for_store(_isolated_home, tmp_path, monkeypatch):
    fake_store = tmp_path / "st-store.json"
    fakebin = tmp_path / "fakebin"
    script = """
import json, os, sys
store = __STORE__
args = sys.argv[1:]
op = args[0]
def load():
    try:
        with open(store, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}
def save(data):
    with open(store, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
if op == "lookup":
    value = load().get(args[args.index("account") + 1])
    if value is None:
        sys.exit(1)
    sys.stdout.write(value)
elif op == "store":
    account = args[args.index("account") + 1]
    data = load()
    data[account] = sys.stdin.read()
    save(data)
elif op == "clear":
    account = args[args.index("account") + 1]
    data = load()
    data.pop(account, None)
    save(data)
else:
    sys.exit(2)
""".replace("__STORE__", repr(str(fake_store)))
    _write_script(fakebin / "secret-tool", script)
    monkeypatch.setenv("PATH", str(fakebin))
    with monkeypatch.context() as m:
        m.setattr(cs.sys, "platform", "linux")
        assert cs.detect_keychain_backend() == "secret-tool"

    saved = cs.save_oauth_token(
        "https://api.premiselabs.co", "org-a", "acc-linux", "ref-linux",
        backend="secret-tool",
    )
    stored_secret = json.loads(fake_store.read_text())[
        "https://api.premiselabs.co|org-a"
    ]
    assert json.loads(stored_secret)["access_token"] == "acc-linux"
    loaded = cs.load_oauth_token(
        "https://api.premiselabs.co", "org-a", backend="secret-tool"
    )
    assert loaded["access_token"] == "acc-linux"
    assert saved["refresh_token"] == "ref-linux"
    assert cs.delete_oauth_token(
        "https://api.premiselabs.co", "org-a", backend="secret-tool"
    ) is True
    assert cs.load_oauth_token(
        "https://api.premiselabs.co", "org-a", backend="secret-tool"
    ) is None


def test_optional_keyring_backend(monkeypatch):
    class FakeKeyring:
        def __init__(self):
            self.values = {}

        def get_password(self, service, account):
            return self.values.get((service, account))

        def set_password(self, service, account, value):
            self.values[(service, account)] = value

        def delete_password(self, service, account):
            del self.values[(service, account)]

    fake = FakeKeyring()
    monkeypatch.setattr(cs, "_keyring_module", lambda: fake)
    cs.save_oauth_token(
        "https://api.premiselabs.co", "org-k", "acc-k", "ref-k", backend="keyring"
    )
    assert cs.load_oauth_token(
        "https://api.premiselabs.co", "org-k", backend="keyring"
    )["access_token"] == "acc-k"
    assert cs.delete_oauth_token(
        "https://api.premiselabs.co", "org-k", backend="keyring"
    ) is True
    assert cs.load_oauth_token(
        "https://api.premiselabs.co", "org-k", backend="keyring"
    ) is None
    fake.values[(cs._OAUTH_SERVICE, "https://api.premiselabs.co|org-bad")] = json.dumps(
        {"api_url": "   ", "org_id": "org-bad", "access_token": "x"}
    )
    assert cs.load_oauth_token(
        "https://api.premiselabs.co", "org-bad", backend="keyring"
    ) is None


def test_oauth_store_corrupt_and_bad_record_fail_closed(_isolated_home, monkeypatch):
    home = _isolated_home
    _no_keychain(monkeypatch)
    store = home / ".tortoise" / "oauth.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{corrupt", encoding="utf-8")
    assert cs.load_oauth_token("https://api.premiselabs.co", "org-a") is None
    with pytest.raises(cs.CredentialStoreError):
        cs.save_oauth_token("https://api.premiselabs.co", "org-a", "acc")
    assert store.read_text(encoding="utf-8") == "{corrupt"

    store.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": {
                    "https://api.premiselabs.co|org-a": {
                        "api_url": "   ",
                        "org_id": "org-a",
                        "access_token": "x",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert cs.load_oauth_token("https://api.premiselabs.co", "org-a") is None


def test_symlinked_tortoise_dir_to_git_tracked_store_refused(
    _isolated_home, tmp_path, monkeypatch
):
    home = _isolated_home
    _no_keychain(monkeypatch)
    repo = tmp_path / "repo"
    store_dir = repo / ".tortoise"
    store_dir.mkdir(parents=True)
    (repo / ".git").mkdir()
    oauth = store_dir / "oauth.json"
    oauth.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": {
                    "https://api.premiselabs.co|org-a": {
                        "api_url": "https://api.premiselabs.co",
                        "org_id": "org-a",
                        "access_token": "from-repo",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    oauth.chmod(0o600)
    _git_track(repo, oauth)
    config = store_dir / "config.json"
    config.write_text(
        json.dumps({"credential_command": ["/bin/echo", "secret"]}), encoding="utf-8"
    )
    config.chmod(0o600)
    subprocess.run(
        ["git", "-C", str(repo), "add", ".tortoise/config.json"],
        check=True,
        capture_output=True,
    )
    (home / ".tortoise").symlink_to(store_dir, target_is_directory=True)

    assert cs.load_oauth_token("https://api.premiselabs.co", "org-a") is None
    with pytest.raises(cs.CredentialStoreError):
        cs.save_oauth_token("https://api.premiselabs.co", "org-a", "acc")
    assert cs.resolve_credential_command() is None


def test_plaintext_oauth_store_concurrent_saves_preserve_entries(
    _isolated_home, monkeypatch
):
    _no_keychain(monkeypatch)
    original_save = cs._save_plaintext_entries

    def slow_save(entries):
        time.sleep(0.03)
        original_save(entries)

    monkeypatch.setattr(cs, "_save_plaintext_entries", slow_save)
    orgs = [f"org-{index}" for index in range(6)]
    barrier = threading.Barrier(len(orgs))
    errors: list[BaseException] = []

    def worker(org: str) -> None:
        try:
            barrier.wait(timeout=5)
            cs.save_oauth_token("https://api.premiselabs.co", org, f"acc-{org}")
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(org,)) for org in orgs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert {item["org_id"] for item in cs.list_oauth_orgs()} == set(orgs)


def test_keychain_refuses_repo_controlled_executable_path(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    fakebin = repo / "bin"
    _write_script(fakebin / "security", "print('{}')\n")
    _write_script(fakebin / "secret-tool", "print('{}')\n")
    monkeypatch.setenv("PATH", str(fakebin))
    monkeypatch.setattr(cs, "_keyring_backend_available", lambda: False)
    with monkeypatch.context() as m:
        m.setattr(cs.sys, "platform", "darwin")
        assert cs.detect_keychain_backend() is None
    with monkeypatch.context() as m:
        m.setattr(cs.sys, "platform", "linux")
        assert cs.detect_keychain_backend() is None


# ---------------------------------------------------------------------------
# Refresh locking + error classification
# ---------------------------------------------------------------------------


def _clock():
    value = [2000.0]
    return value, lambda: value[0]


def test_refresh_rereads_under_lock_and_distinguishes_errors(
    _isolated_home, monkeypatch
):
    _no_keychain(monkeypatch)
    clock, now_fn = _clock()
    cs.save_oauth_token(
        "https://api.premiselabs.co", "org-a", "a0", "r0",
        expires_at=clock[0] - 10, updated_at=clock[0] - 100,
    )

    calls = []

    def transient(rt):
        calls.append(rt)
        raise cs.TransientRefreshError("timeout")

    with pytest.raises(cs.TransientRefreshError):
        cs.refresh_oauth_token_locked(
            "https://api.premiselabs.co", "org-a", transient, now_fn=now_fn
        )
    stored = cs.load_oauth_token("https://api.premiselabs.co", "org-a")
    assert (stored["access_token"], stored["refresh_token"]) == ("a0", "r0")

    def transient_dict(rt):
        return {"error": "temporarily_unavailable", "error_description": "later"}

    with pytest.raises(cs.TransientRefreshError):
        cs.refresh_oauth_token_locked(
            "https://api.premiselabs.co", "org-a", transient_dict, now_fn=now_fn
        )
    stored = cs.load_oauth_token("https://api.premiselabs.co", "org-a")
    assert (stored["access_token"], stored["refresh_token"]) == ("a0", "r0")

    rotated = cs.refresh_oauth_token_locked(
        "https://api.premiselabs.co",
        "org-a",
        lambda rt: {
            "access_token": "a1",
            "refresh_token": "r1",
            "expires_in": 3600,
            "scope": "read",
        },
        now_fn=now_fn,
    )
    assert rotated["access_token"] == "a1"
    assert rotated["refresh_token"] == "r1"
    assert rotated["expires_at"] == clock[0] + 3600
    assert rotated["scope"] == "read"

    def must_not_run(rt):
        raise AssertionError("fresh token should not refresh")

    fresh = cs.refresh_oauth_token_locked(
        "https://api.premiselabs.co", "org-a", must_not_run, now_fn=now_fn
    )
    assert fresh["access_token"] == "a1"

    clock[0] += 4000
    with pytest.raises(cs.InvalidGrantError):
        cs.refresh_oauth_token_locked(
            "https://api.premiselabs.co",
            "org-a",
            lambda rt: {"error": "invalid_grant"},
            now_fn=now_fn,
        )
    dead = cs.load_oauth_token("https://api.premiselabs.co", "org-a")
    assert dead["access_token"] == "a1"
    assert dead["refresh_token"] is None


def test_refresh_concurrent_threads_rotate_once(_isolated_home, monkeypatch):
    _no_keychain(monkeypatch)
    cs.save_oauth_token(
        "https://api.premiselabs.co", "org-a", "a0", "r0", expires_at=time.time() - 10
    )
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def refresher(refresh_token):
        calls.append(refresh_token)
        entered.set()
        release.wait(timeout=5)
        return {
            "access_token": "a1",
            "refresh_token": "r1",
            "expires_at": time.time() + 3600,
        }

    results: list[dict] = []
    errors: list[BaseException] = []

    def worker():
        try:
            results.append(
                cs.refresh_oauth_token_locked(
                    "https://api.premiselabs.co", "org-a", refresher
                )
            )
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)

    first = threading.Thread(target=worker)
    first.start()
    assert entered.wait(timeout=5)
    second = threading.Thread(target=worker)
    second.start()
    time.sleep(0.15)
    assert len(calls) == 1
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert not errors
    assert len(calls) == 1
    assert [r["access_token"] for r in results] == ["a1", "a1"]
    stored = cs.load_oauth_token("https://api.premiselabs.co", "org-a")
    assert stored["refresh_token"] == "r1"
    lock_file = cs.refresh_lock_path()
    assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600


def test_refresh_lock_refuses_symlink(_isolated_home, monkeypatch):
    _no_keychain(monkeypatch)
    target = _isolated_home / "lock-target"
    target.write_text("x", encoding="utf-8")
    lock = cs.refresh_lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.symlink_to(target)
    with pytest.raises(cs.CredentialStoreError):
        cs.refresh_oauth_token_locked(
            "https://api.premiselabs.co",
            "org-a",
            lambda rt: {"access_token": "x", "expires_at": 9999999999},
        )


# ---------------------------------------------------------------------------
# credential_command runner
# ---------------------------------------------------------------------------


def test_credential_command_runs_hardened_with_cache_and_invalidation(
    _isolated_home, tmp_path, monkeypatch
):
    home = _isolated_home
    dump = tmp_path / "dump.json"
    count = tmp_path / "runs.txt"
    script = _write_script(
        tmp_path / "bin" / "fake-op",
        """
import json, os, sys
dump, count = sys.argv[1], sys.argv[2]
with open(count, "a", encoding="utf-8") as fh:
    fh.write("run\\n")
with open(dump, "w", encoding="utf-8") as fh:
    json.dump({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "stdin": sys.stdin.read(),
    }, fh)
sys.stdout.write("supersecret\\n")
""",
    )
    _write_config(
        home,
        {"credential_command": [str(script), str(dump), str(count)]},
    )
    monkeypatch.setenv("TORTOISE_API_KEY", "ambient-api-key")
    monkeypatch.setenv("GIT_DIR", "/evil/git")
    monkeypatch.setenv("AMBIENT_UNLISTED", "1")
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "op-token")
    monkeypatch.setenv("BWS_ACCESS_TOKEN", "bws-token")
    monkeypatch.setenv("LANG", "C.UTF-8")

    assert cs.resolve_credential_command(now=1000.0) == "supersecret"
    recorded = json.loads(dump.read_text(encoding="utf-8"))
    assert recorded["cwd"] == str(home)
    assert recorded["stdin"] == ""
    assert recorded["argv"] == [str(dump), str(count)]
    env = recorded["env"]
    assert env["HOME"] == str(home)
    assert env["OP_SERVICE_ACCOUNT_TOKEN"] == "op-token"
    assert env["BWS_ACCESS_TOKEN"] == "bws-token"
    assert env["LANG"] == "C.UTF-8"
    for forbidden in ("TORTOISE_API_KEY", "GIT_DIR", "AMBIENT_UNLISTED"):
        assert forbidden not in env
    assert len(count.read_text(encoding="utf-8").splitlines()) == 1

    assert cs.resolve_credential_command(now=1100.0) == "supersecret"
    assert len(count.read_text(encoding="utf-8").splitlines()) == 1
    assert cs.resolve_credential_command(now=1301.0) == "supersecret"
    assert len(count.read_text(encoding="utf-8").splitlines()) == 2
    cs.invalidate_credential_command()
    assert cs.resolve_credential_command(now=1302.0) == "supersecret"
    assert len(count.read_text(encoding="utf-8").splitlines()) == 3


def test_credential_command_org_selection_cache_invalidation_and_no_interpolation(
    _isolated_home, tmp_path
):
    home = _isolated_home
    dump = tmp_path / "dump.json"
    argv_by_name = {}
    for name in ("default", "org-a", "org-b"):
        script = _write_script(
            tmp_path / "bin" / f"cmd-{name}",
            f"import json, sys\n"
            f"with open({str(tmp_path / ('count-' + name))!r}, 'a') as fh:\n"
            f"    fh.write('run\\n')\n"
            f"with open({str(dump)!r}, 'w') as fh:\n"
            f"    json.dump(sys.argv[1:], fh)\n"
            f"sys.stdout.write({name!r} + '\\n')\n",
        )
        argv_by_name[name] = [str(script), "literal"]
    _write_config(
        home,
        {
            "credential_command": argv_by_name["default"],
            "orgs": {
                "org-a": {"credential_command": argv_by_name["org-a"]},
                "org-b": {"credential_command": argv_by_name["org-b"]},
            },
        },
    )
    assert cs.resolve_credential_command("org-a", now=100.0) == "org-a"
    assert json.loads(dump.read_text()) == ["literal"]  # org_id is never argv
    assert cs.resolve_credential_command("org-a", now=100.0) == "org-a"
    assert cs.resolve_credential_command("org-b", now=100.0) == "org-b"
    assert cs.resolve_credential_command(None, now=100.0) == "default"
    assert cs.resolve_credential_command(None, now=100.0) == "default"

    cs.invalidate_credential_command("org-a")
    assert cs.resolve_credential_command("org-a", now=101.0) == "org-a"
    assert cs.resolve_credential_command("org-b", now=101.0) == "org-b"
    assert cs.resolve_credential_command(None, now=101.0) == "default"
    assert cs.resolve_credential_command("unknown-org", now=101.0) == "default"
    assert json.loads(dump.read_text()) == ["literal"]
    def run_count(name: str) -> int:
        return len((tmp_path / f"count-{name}").read_text().splitlines())

    assert run_count("org-a") == 2
    assert run_count("org-b") == 1
    assert run_count("default") == 2
    # A padded org id must select that org's own command, never the default's.
    assert cs.resolve_credential_command(" org-b ", now=101.0) == "org-b"


def test_credential_command_hardening_rejections(_isolated_home, tmp_path, monkeypatch):
    home = _isolated_home

    # Shell string is rejected by the schema.
    _write_config(home, {"credential_command": "op read secret"})
    assert cs.resolve_credential_command() is None

    _write_script(tmp_path / "bin" / "tool", "print('ok')\n")
    for relative in ("./tool", "bin/tool"):
        _write_config(home, {"credential_command": [relative]})
        with pytest.raises(cs.CredentialCommandError, match="relative"):
            cs.resolve_credential_command()

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    repo_script = _write_script(repo / "tool", "print('ok')\n")
    _write_config(home, {"credential_command": [str(repo_script)]})
    with pytest.raises(cs.CredentialCommandError, match="git work tree"):
        cs.resolve_credential_command()

    evil_dir = tmp_path / "evil"
    good_dir = tmp_path / "good"
    _write_script(evil_dir / "op", "print('evil')\n")
    _write_script(good_dir / "op", "print('good')\n")
    monkeypatch.chdir(evil_dir)
    monkeypatch.setenv("PATH", f".{os.pathsep}{good_dir}")
    _write_config(home, {"credential_command": ["op"]})
    assert cs.resolve_credential_command() == "good"
    cs.invalidate_credential_command()
    monkeypatch.setenv("PATH", f".{os.pathsep}relative")
    with pytest.raises(cs.CredentialCommandError, match="not found"):
        cs.resolve_credential_command()

    cases = [
        ("print('x' * 70000)", "64 KiB"),
        ("print('line1\\nline2')", "control-character"),
        ("print('')", "empty"),
        ("print()", "empty"),
        ("import sys; sys.stdout.write('leaked-secret'); sys.exit(3)", "status 3"),
        ("import sys; sys.stdout.write('bad\\x01secret')", "control-character"),
    ]
    for index, (body, pattern) in enumerate(cases):
        bad = _write_script(tmp_path / "bin" / f"bad-{index}", body + "\n")
        _write_config(home, {"credential_command": [str(bad)]})
        cs.invalidate_credential_command()
        with pytest.raises(cs.CredentialCommandError, match=pattern) as excinfo:
            cs.resolve_credential_command()
        assert "leaked-secret" not in str(excinfo.value)
        assert "bad\\x01secret" not in str(excinfo.value)

    noisy = _write_script(
        tmp_path / "bin" / "noisy",
        "import sys; sys.stderr.write('x' * 200000); sys.stdout.write('ok')\n",
    )
    _write_config(home, {"credential_command": [str(noisy)]})
    cs.invalidate_credential_command()
    assert cs.resolve_credential_command() == "ok"


def test_credential_command_timeout_bounds_descendant_holding_stdout(
    _isolated_home, tmp_path, monkeypatch
):
    home = _isolated_home
    spawner = _write_script(
        tmp_path / "bin" / "spawner",
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "sys.stdout.write('ok\\n')\n",
    )
    _write_config(home, {"credential_command": [str(spawner)]})
    started = time.monotonic()
    assert cs.resolve_credential_command() == "ok"
    assert time.monotonic() - started < 8.0

    hanger = _write_script(
        tmp_path / "bin" / "hanger",
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "sys.stdout.write('partial')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n",
    )
    _write_config(home, {"credential_command": [str(hanger)]})
    cs.invalidate_credential_command()
    monkeypatch.setattr(cs, "_CREDENTIAL_COMMAND_TIMEOUT_S", 1.0)
    started = time.monotonic()
    with pytest.raises(cs.CredentialCommandError, match="timed out"):
        cs.resolve_credential_command()
    assert time.monotonic() - started < 8.0


def test_unresolvable_home_dir_fails_closed(_isolated_home, monkeypatch):
    def _boom(cls):
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(cs.Path, "home", classmethod(_boom))
    assert cs.load_oauth_token("https://api.example.com", "org-a", backend="plaintext") is None
    assert cs.trusted_org_for("/some/repo") is None
    assert cs.load_credential_command_config() == {"orgs": {}}
    with pytest.raises(cs.CredentialStoreError):
        cs.trust_project("/some/repo", "org-a")
    assert cs.resolve_credential_command() is None


def test_credential_command_config_symlink_git_tracked_and_readable(
    _isolated_home, tmp_path, monkeypatch, capsys
):
    home = _isolated_home
    script = _write_script(tmp_path / "bin" / "tool", "print('secret')\n")
    real_cfg = _write_config(home, {"credential_command": [str(script)]})
    real_cfg.chmod(0o644)

    assert cs.resolve_credential_command() == "secret"
    assert "mode 0644" in capsys.readouterr().err
    cs.invalidate_credential_command()
    assert cs.resolve_credential_command() == "secret"
    assert capsys.readouterr().err == ""

    real_cfg.unlink()
    elsewhere = tmp_path / "cfg.json"
    elsewhere.write_text(json.dumps({"credential_command": [str(script)]}), encoding="utf-8")
    real_cfg.symlink_to(elsewhere)
    cs.invalidate_credential_command()
    assert cs.resolve_credential_command() is None
    assert "symlink" in capsys.readouterr().err

    real_cfg.unlink()
    real_cfg.write_text(json.dumps({"credential_command": [str(script)]}), encoding="utf-8")
    real_cfg.chmod(0o600)
    _git_track(home, real_cfg)
    cs.invalidate_credential_command()
    assert cs.resolve_credential_command() is None


# ---------------------------------------------------------------------------
# Trust store
# ---------------------------------------------------------------------------


def test_trust_store_roundtrip_and_security(_isolated_home, tmp_path, capsys):
    root = tmp_path / "checkout"
    root.mkdir()
    store = _isolated_home / ".tortoise" / "trusted_projects.json"
    assert cs.trusted_org_for(root) is None
    assert cs.is_project_org_trusted(root, "org-a") is False

    cs.trust_project(root, " org-a ")
    assert store.is_file()
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    data = json.loads(store.read_text(encoding="utf-8"))
    assert data == {"version": 1, "projects": {str(root.resolve()): "org-a"}}
    assert cs.trusted_org_for(root) == "org-a"
    assert cs.is_project_org_trusted(root, "org-a") is True
    assert cs.is_project_org_trusted(root, "org-b") is False

    assert cs.untrust_project(root) is True
    assert cs.trusted_org_for(root) is None
    assert cs.untrust_project(root) is False


def test_trust_store_fail_closed_on_corrupt_symlink_and_git_tracked(
    _isolated_home, tmp_path
):
    home = _isolated_home
    root = tmp_path / "checkout"
    root.mkdir()
    store = home / ".tortoise" / "trusted_projects.json"
    store.parent.mkdir(parents=True, exist_ok=True)

    store.write_text("{corrupt", encoding="utf-8")
    assert cs.trusted_org_for(root) is None
    assert cs.is_project_org_trusted(root, "org-a") is False
    with pytest.raises(cs.CredentialStoreError):
        cs.trust_project(root, "org-a")

    store.unlink()
    target = tmp_path / "real-trust.json"
    target.write_text(
        json.dumps({"version": 1, "projects": {str(root.resolve()): "org-a"}}),
        encoding="utf-8",
    )
    store.symlink_to(target)
    assert cs.trusted_org_for(root) is None
    with pytest.raises(cs.CredentialStoreError):
        cs.trust_project(root, "org-a")

    store.unlink()
    store.write_text(
        json.dumps({"version": 1, "projects": {str(root.resolve()): "org-a"}}),
        encoding="utf-8",
    )
    _git_track(home, store)
    assert cs.trusted_org_for(root) is None
    assert cs.is_project_org_trusted(root, "org-a") is False
    with pytest.raises(cs.CredentialStoreError):
        cs.trust_project(root, "org-a")
