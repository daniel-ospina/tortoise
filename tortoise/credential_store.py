"""Client-side credential storage and hardened credential_command execution (#17315).

Four independent concerns live here, all stdlib-only (the optional ``keyring``
package is imported lazily):

* multi-org OAuth token storage keyed by ``(normalized_api_url, org_id)`` — OS
  keychain first, explicit versioned ``~/.tortoise/oauth.json`` fallback;
* a cross-platform refresh lock with reread-under-lock and RFC 9700 error
  classification (``invalid_grant`` is terminal, transient failures preserve tokens);
* a hardened ``credential_command`` runner (user-home config only, argv list,
  shell=False, scrubbed env, bounded output, short TTL cache);
* a local checkout trust store mapping canonical project roots to trusted org ids.

OAuth tokens live in a separate file from ``~/.tortoise/credentials.json`` on
purpose: the onboarding writer rewrites that JSON wholesale and would wipe them.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_OAUTH_VERSION = 1
_OAUTH_INDEX_VERSION = 1
_TRUST_VERSION = 1
_OAUTH_SERVICE = "tortoise-oauth"
_MAX_STORE_BYTES = 1024 * 1024
_MAX_CONFIG_BYTES = 64 * 1024
_MAX_SECRET_STDOUT_BYTES = 64 * 1024
_GIT_QUERY_TIMEOUT_S = 5.0
_CREDENTIAL_COMMAND_TIMEOUT_S = 10.0
#: Grace after the command exits for its stdout pipe to reach EOF before the
#: session is killed (a descendant may hold the write end open).
_PIPE_DRAIN_GRACE_S = 0.5
CREDENTIAL_COMMAND_TTL_S = 300.0

#: Default for headless hosts without a keychain tool: fall back to the 0600
#: ``oauth.json`` file with a LOUD one-time warning rather than failing login.
#: Pass ``allow_plaintext_fallback=False`` (or set this to False) to refuse.
PLAINTEXT_FALLBACK_DEFAULT = True

_DEFAULT_ORG_CACHE_KEY = "__default__"
_TRUSTED_SYSTEM_EXEC_DIRS = (
    "/bin",
    "/sbin",
    "/usr/bin",
    "/usr/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
)

_WARNED_READABLE_STORES: set[str] = set()
_WARNED_TRACKED_STORES: set[str] = set()
_WARNED_STORE_ISSUES: set[str] = set()
_WARNED_BACKEND_ERRORS: set[str] = set()
_WARNED_PLAINTEXT_FALLBACK = False

_CREDENTIAL_COMMAND_CACHE: dict[tuple[str, tuple[str, ...]], tuple[str, float]] = {}
_CREDENTIAL_COMMAND_CACHE_LOCK = threading.Lock()


class CredentialStoreError(RuntimeError):
    """A credential store operation was refused or failed."""


class CredentialStoreUnavailable(CredentialStoreError):
    """No usable keychain backend and plaintext fallback is disabled."""


class CredentialCommandError(CredentialStoreError):
    """A configured credential_command failed or produced an unsafe secret."""


class RefreshError(CredentialStoreError):
    """Base class for OAuth refresh failures."""


class TransientRefreshError(RefreshError):
    """A retryable failure — the stored refresh token is still valid."""


class InvalidGrantError(RefreshError):
    """A terminal ``invalid_grant`` — the refresh token is dead (RFC 9700)."""


# ---------------------------------------------------------------------------
# Shared safety helpers
# ---------------------------------------------------------------------------


def _warn(line: str) -> None:
    """Write one warning to stderr, never raising and never falling back to stdout."""
    if sys.stderr is None:
        return
    with contextlib.suppress(OSError, ValueError):
        print(line, file=sys.stderr)


def _warn_once(bucket: set[str], key: str, line: str) -> None:
    if key in bucket:
        return
    bucket.add(key)
    _warn(line)


def _tortoise_home() -> Path | None:
    """Return ``~/.tortoise``, or None when the host cannot resolve a home dir.

    ``Path.home()`` raises ``RuntimeError`` on a container UID with no passwd
    entry; callers fail closed rather than crashing the request path.
    """
    try:
        home = Path.home()
    except (RuntimeError, OSError):
        return None
    return home / ".tortoise"


def _warn_no_home(what: str) -> None:
    _warn_once(
        _WARNED_STORE_ISSUES,
        f"nohome:{what}",
        f"⚠️  cannot resolve the user home directory — ignoring {what}.",
    )


def configured_org_id() -> str | None:
    """Return the org id declared in ``~/.tortoise/credentials.json``, if any.

    Non-secret identity hint shared by spool destination resolution and the Pi
    adapter (which reads the same file) so unrouted captures freeze one org.
    """
    home = _tortoise_home()
    if home is None:
        return None
    path = home / "credentials.json"
    try:
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > _MAX_CONFIG_BYTES:
            return None
    except OSError:
        return None
    try:
        from tortoise import mcp_client as _mcp_client
        if _mcp_client._is_repo_controlled(path, False):
            _mcp_client._warn_if_store_is_git_tracked(path)
            return None
    except Exception:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    org = raw.get("org_id")
    return org.strip() if isinstance(org, str) and org.strip() else None


def store_path() -> Path | None:
    home = _tortoise_home()
    return None if home is None else home / "oauth.json"


def index_path() -> Path | None:
    home = _tortoise_home()
    return None if home is None else home / "oauth-index.json"


def credential_command_config_path() -> Path | None:
    home = _tortoise_home()
    return None if home is None else home / "config.json"


def trust_store_path() -> Path | None:
    home = _tortoise_home()
    return None if home is None else home / "trusted_projects.json"


def refresh_lock_path() -> Path | None:
    home = _tortoise_home()
    return None if home is None else home / ".refresh.lock"


def store_lock_path() -> Path | None:
    home = _tortoise_home()
    return None if home is None else home / ".oauth.lock"


def _in_a_git_work_tree(directory: Path) -> bool:
    """Whether a `.git` entry sits at or above ``directory`` (fail-closed on OSError)."""
    try:
        bases = [directory]
        resolved = directory.resolve(strict=False)
        if resolved != directory:
            bases.append(resolved)
        return any(
            (candidate / ".git").exists()
            for base in bases
            for candidate in (base, *base.parents)
        )
    except (OSError, RuntimeError):
        return True


def _git_tracks(path: Path) -> bool:
    """Whether git tracks ``path``; a fatal git error fails CLOSED inside a git tree.

    The ambient environment is scrubbed so ``GIT_DIR`` / ``GIT_INDEX_FILE`` cannot
    make git answer about a different repository or index than this path.
    """
    try:
        completed = subprocess.run(
            ["git", "-C", str(path.parent), "ls-files", "--error-unmatch", "--", path.name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env={
                key: value
                for key, value in os.environ.items()
                if not key.startswith("GIT_")
            }
            | {"GIT_TERMINAL_PROMPT": "0"},
            timeout=_GIT_QUERY_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return _in_a_git_work_tree(path.parent)
    if completed.returncode == 0:
        return True
    if completed.returncode == 1:
        return False
    return _in_a_git_work_tree(path.parent)


def _is_git_tracked_store(path: Path) -> bool:
    parent = path.parent
    try:
        real_parent = parent.resolve(strict=False)
    except (OSError, RuntimeError):
        return True
    if not (_in_a_git_work_tree(parent) or _in_a_git_work_tree(real_parent)):
        return False
    # Check the RESOLVED parent: a symlinked ~/.tortoise -> <repo>/.tortoise must
    # still be caught by git ls-files ([#17315 review]).
    return _git_tracks(real_parent / path.name)


def _warn_tracked(path: Path, label: str) -> None:
    key = str(path)
    if key in _WARNED_TRACKED_STORES:
        return
    _WARNED_TRACKED_STORES.add(key)
    _warn(
        f"⚠️  {path} is tracked by git (or sits in an unchecked git work tree) — a "
        f"repository can commit that file, so it is refused as a {label} store and IGNORED."
    )


def _warn_if_readable(path: Path) -> None:
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        return
    if not mode & 0o077:
        return
    key = str(path)
    if key in _WARNED_READABLE_STORES:
        return
    _WARNED_READABLE_STORES.add(key)
    _warn(
        f"⚠️  {path} is mode {mode:04o} — group/other can read the secret stored in it. "
        f"Fix: chmod 600 {path}"
    )


def _warn_symlink(path: Path, label: str) -> None:
    _warn_once(
        _WARNED_STORE_ISSUES,
        f"symlink:{path}",
        f"⚠️  {path} is a symlink — refused as a {label} store.",
    )


def _check_store_safety(path: Path, label: str) -> str:
    """Return 'absent', 'ok', or 'unsafe' (warning emitted for unsafe)."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        if _is_git_tracked_store(path):
            _warn_tracked(path, label)
            return "unsafe"
        return "absent"
    except OSError:
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"uninspectable:{path}",
            f"⚠️  {path}: cannot inspect {label} store — ignoring it.",
        )
        return "unsafe"
    if stat.S_ISLNK(st.st_mode):
        _warn_symlink(path, label)
        return "unsafe"
    if not stat.S_ISREG(st.st_mode):
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"notregular:{path}",
            f"⚠️  {path}: not a regular file — ignoring {label} store.",
        )
        return "unsafe"
    if _is_git_tracked_store(path):
        _warn_tracked(path, label)
        return "unsafe"
    _warn_if_readable(path)
    return "ok"


def _assert_writable_store(path: Path, label: str) -> None:
    safety = _check_store_safety(path, label)
    if safety == "unsafe":
        raise CredentialStoreError(f"refusing unsafe {label} store path: {path}")


def _atomic_write_private(path: Path, text: str) -> None:
    """Atomically write a 0600 file: mkstemp in the same dir, fchmod, fsync, replace."""
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=str(directory))
    tmp = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = -1
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
            with contextlib.suppress(OSError):
                dir_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _strip_one_trailing_newline(text: str) -> str:
    if text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n"):
        return text[:-1]
    return text


# ---------------------------------------------------------------------------
# OAuth store
# ---------------------------------------------------------------------------


def normalize_api_url(api_url: str) -> str:
    """Canonical form for the ``(api_url, org_id)`` store key."""
    if not isinstance(api_url, str):
        raise ValueError("api_url must be a string")
    value = api_url.strip()
    if not value:
        raise ValueError("api_url must be non-empty")
    try:
        parts = urlsplit(value)
        value = urlunsplit(
            (
                parts.scheme.lower(),
                parts.netloc.lower(),
                parts.path.rstrip("/"),
                parts.query,
                parts.fragment,
            )
        )
    except ValueError:
        pass
    return value.rstrip("/")


def _validate_org_id(org_id: str) -> str:
    if not isinstance(org_id, str) or not org_id.strip():
        raise ValueError("org_id must be a non-empty string")
    return org_id.strip()


def _entry_key(api_url: str, org_id: str) -> str:
    return f"{normalize_api_url(api_url)}|{_validate_org_id(org_id)}"


def _coerce_record(raw: Any, api_url: str, org_id: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    raw_api = raw.get("api_url")
    if raw_api is not None:
        try:
            if normalize_api_url(str(raw_api)) != api_url:
                return None
        except ValueError:
            return None
    raw_org = raw.get("org_id")
    if raw_org is not None and raw_org != org_id:
        return None
    return {
        "api_url": api_url,
        "org_id": org_id,
        "org_name": raw.get("org_name"),
        "client_id": raw.get("client_id"),
        "access_token": raw.get("access_token"),
        "refresh_token": raw.get("refresh_token"),
        "expires_at": raw.get("expires_at"),
        "scope": raw.get("scope"),
        "updated_at": raw.get("updated_at"),
    }


def _load_plaintext_entries() -> dict[str, dict[str, Any]] | None:
    """Read oauth.json; {} only when ABSENT, None when unsafe/corrupt (fail closed)."""
    path = store_path()
    if path is None:
        _warn_no_home("the OAuth store")
        return None
    try:
        st = path.lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"inspect:{path}",
            f"⚠️  {path}: cannot inspect OAuth store — ignoring it.",
        )
        return None
    if stat.S_ISLNK(st.st_mode):
        _warn_symlink(path, "OAuth")
        return None
    if not stat.S_ISREG(st.st_mode):
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"notregular:{path}",
            f"⚠️  {path}: not a regular file — ignoring OAuth store.",
        )
        return None
    if _is_git_tracked_store(path):
        _warn_tracked(path, "OAuth")
        return None
    _warn_if_readable(path)
    if st.st_size > _MAX_STORE_BYTES:
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"oversized:{path}",
            f"⚠️  {path}: OAuth store is too large — ignoring it.",
        )
        return None
    try:
        raw = path.read_bytes()
        if len(raw) > _MAX_STORE_BYTES:
            raise ValueError("oversized")
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"malformed:{path}",
            f"⚠️  {path}: malformed OAuth store — ignoring it.",
        )
        return None
    if not isinstance(data, dict) or data.get("version") != _OAUTH_VERSION:
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"version:{path}",
            f"⚠️  {path}: unsupported OAuth store version — ignoring it.",
        )
        return None
    entries = data.get("entries")
    if not isinstance(entries, dict):
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"malformed:{path}",
            f"⚠️  {path}: OAuth store entries must be an object — ignoring it.",
        )
        return None
    return {
        key: value
        for key, value in entries.items()
        if isinstance(key, str) and isinstance(value, dict)
    }


def _save_plaintext_entries(entries: dict[str, dict[str, Any]]) -> None:
    path = store_path()
    if path is None:
        raise CredentialStoreError("cannot resolve the user home directory")
    _assert_writable_store(path, "OAuth")
    payload = {"version": _OAUTH_VERSION, "entries": entries}
    _atomic_write_private(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _read_index() -> tuple[str, dict[str, dict[str, Any]]]:
    """Return (status, entries) for the keychain metadata index.

    status is 'absent' | 'ok' | 'unsafe' | 'invalid' — the same fail-closed
    split `_read_trust_store` uses, so a corrupt index is never silently wiped.
    """
    path = index_path()
    if path is None:
        _warn_no_home("the OAuth index")
        return "unsafe", {}
    safety = _check_store_safety(path, "OAuth index")
    if safety == "absent":
        return "absent", {}
    if safety == "unsafe":
        return "unsafe", {}
    try:
        st = path.stat()
        if st.st_size > _MAX_STORE_BYTES:
            raise ValueError("oversized")
        raw = path.read_bytes()
        if len(raw) > _MAX_STORE_BYTES:
            raise ValueError("oversized")
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"oauth-index:{path}",
            f"⚠️  {path}: corrupt OAuth index — ignoring it.",
        )
        return "invalid", {}
    if (not isinstance(data, dict)
            or data.get("version") != _OAUTH_INDEX_VERSION
            or not isinstance(data.get("entries"), dict)):
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"oauth-index-version:{path}",
            f"⚠️  {path}: unsupported OAuth index — ignoring it.",
        )
        return "invalid", {}
    return "ok", {
        key: value
        for key, value in data["entries"].items()
        if isinstance(key, str) and isinstance(value, dict)
    }


def _load_index() -> dict[str, dict[str, Any]]:
    status, entries = _read_index()
    return entries if status in ("ok", "absent") else {}


def _update_index(record: Mapping[str, Any], *, remove: bool = False) -> None:
    path = index_path()
    lock_path = store_lock_path()
    if path is None or lock_path is None:
        raise CredentialStoreError("cannot resolve the user home directory")
    norm = normalize_api_url(str(record["api_url"]))
    org = _validate_org_id(str(record["org_id"]))
    key = _entry_key(norm, org)
    with _refresh_file_lock(lock_path):
        status, entries = _read_index()
        if status == "unsafe":
            raise CredentialStoreError(f"refusing unsafe OAuth index: {path}")
        if status == "invalid":
            raise CredentialStoreError(
                f"refusing to overwrite corrupt OAuth index: {path}")
        if remove:
            entries.pop(key, None)
        else:
            entries[key] = {
                "api_url": norm,
                "org_id": org,
                "org_name": record.get("org_name"),
                "expires_at": record.get("expires_at"),
                "updated_at": record.get("updated_at"),
            }
        _assert_writable_store(path, "OAuth index")
        payload = {"version": _OAUTH_INDEX_VERSION, "entries": entries}
        _atomic_write_private(
            path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
        )


def _remember_index(record: Mapping[str, Any]) -> None:
    try:
        _update_index(record)
    except Exception as exc:
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"index-write:{record.get('api_url')}|{record.get('org_id')}",
            f"⚠️  could not update OAuth index: {type(exc).__name__}",
        )


def _forget_index(api_url: str, org_id: str) -> None:
    try:
        _update_index({"api_url": api_url, "org_id": org_id}, remove=True)
    except Exception as exc:
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"index-delete:{api_url}|{org_id}",
            f"⚠️  could not update OAuth index: {type(exc).__name__}",
        )


def _keyring_module() -> Any | None:
    try:
        import keyring  # type: ignore[import-not-found]
    except Exception:
        return None
    return keyring


def _keyring_backend_available() -> bool:
    keyring = _keyring_module()
    if keyring is None:
        return False
    try:
        backend = keyring.get_keyring()
    except Exception:
        return False
    if type(backend).__module__ == "keyring.backends.fail":
        return False
    try:
        if getattr(backend, "priority", 1) <= 0:
            return False
    except Exception:
        pass
    return True


def _resolve_keychain_program(name: str) -> str | None:
    """Resolve a keychain CLI over the sanitized PATH with the same trusted-exe rules."""
    sanitized = _sanitize_path_env()
    if not sanitized:
        return None
    found = shutil.which(name, path=sanitized)
    if not found:
        return None
    try:
        return str(_validate_executable_file(Path(found), name))
    except CredentialCommandError:
        return None


def _keychain_child_env(home: Path) -> dict[str, str]:
    """Minimal env for keychain CLIs — no ambient TORTOISE_*, GIT_*, or OP_/BWS_ vars."""
    env: dict[str, str] = {"HOME": str(home)}
    sanitized = _sanitize_path_env()
    if sanitized:
        env["PATH"] = sanitized
    for key in (
        "USER",
        "LOGNAME",
        "LANG",
        "TERM",
        "SSH_AUTH_SOCK",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
        "DISPLAY",
        "SystemRoot",
    ):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    return env


def detect_keychain_backend() -> str | None:
    """Pick the native keychain tool for this host, else a working keyring."""
    if sys.platform == "darwin" and _resolve_keychain_program("security") is not None:
        return "macos-security"
    if sys.platform.startswith("linux") and _resolve_keychain_program("secret-tool") is not None:
        return "secret-tool"
    if _keyring_backend_available():
        return "keyring"
    return None


def _warn_plaintext_fallback() -> None:
    global _WARNED_PLAINTEXT_FALLBACK
    if _WARNED_PLAINTEXT_FALLBACK:
        return
    _WARNED_PLAINTEXT_FALLBACK = True
    _warn(
        f"⚠️  OS keychain unavailable — storing OAuth tokens in plaintext at "
        f"{store_path() or '~/.tortoise/oauth.json'} (mode 0600). Install a keychain backend (macOS "
        f"`security`, Linux `secret-tool`, or the optional `keyring` package) or pass "
        f"allow_plaintext_fallback=False to refuse."
    )


def _resolve_backend(backend: str | None, allow_plaintext_fallback: bool | None) -> str | None:
    if backend == "plaintext":
        _warn_plaintext_fallback()
        return "plaintext"
    if backend in ("macos-security", "secret-tool", "keyring"):
        return backend
    if backend not in (None, "keychain", "auto"):
        raise CredentialStoreError(f"unknown credential backend: {backend!r}")
    detected = detect_keychain_backend()
    if detected is not None:
        return detected
    allow = (
        PLAINTEXT_FALLBACK_DEFAULT
        if allow_plaintext_fallback is None
        else bool(allow_plaintext_fallback)
    )
    if not allow:
        return None
    _warn_plaintext_fallback()
    return "plaintext"


def _run_backend_command(
    argv: list[str], *, input_data: str | None = None
) -> subprocess.CompletedProcess[bytes] | None:
    """Run a keychain CLI without ever logging argv (macOS -w carries the secret)."""
    try:
        home = Path.home()
        env = _keychain_child_env(home)
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "shell": False,
            "timeout": _CREDENTIAL_COMMAND_TIMEOUT_S,
            "check": False,
            "env": env,
        }
        if input_data is not None:
            kwargs["input"] = input_data.encode("utf-8")
        else:
            kwargs["stdin"] = subprocess.DEVNULL
        return subprocess.run(argv, **kwargs)
    except (OSError, RuntimeError) as exc:
        _warn_once(
            _WARNED_BACKEND_ERRORS,
            f"env:{type(exc).__name__}",
            f"⚠️  credential backend environment failed: {type(exc).__name__}",
        )
        return None
    except subprocess.TimeoutExpired:
        _warn_once(
            _WARNED_BACKEND_ERRORS,
            "timeout",
            "⚠️  credential backend command timed out.",
        )
        return None
    except (subprocess.SubprocessError, ValueError) as exc:
        _warn_once(
            _WARNED_BACKEND_ERRORS,
            f"error:{type(exc).__name__}",
            f"⚠️  credential backend command failed: {type(exc).__name__}",
        )
        return None


def _keychain_account(api_url: str, org_id: str) -> str:
    return _entry_key(api_url, org_id)


def _keychain_read(backend: str, api_url: str, org_id: str) -> str | None:
    account = _keychain_account(api_url, org_id)
    if backend == "macos-security":
        program = _resolve_keychain_program("security")
        if program is None:
            return None
        completed = _run_backend_command(
            [program, "find-generic-password", "-s", _OAUTH_SERVICE, "-a", account, "-w"]
        )
        if completed is None or completed.returncode != 0:
            return None
        try:
            value = completed.stdout.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return _strip_one_trailing_newline(value)
    if backend == "secret-tool":
        program = _resolve_keychain_program("secret-tool")
        if program is None:
            return None
        completed = _run_backend_command(
            [program, "lookup", "service", _OAUTH_SERVICE, "account", account]
        )
        if completed is None or completed.returncode != 0:
            return None
        try:
            value = completed.stdout.decode("utf-8")
        except UnicodeDecodeError:
            return None
        value = _strip_one_trailing_newline(value)
        return value or None
    if backend == "keyring":
        keyring = _keyring_module()
        if keyring is None:
            return None
        try:
            return keyring.get_password(_OAUTH_SERVICE, account)
        except Exception as exc:
            _warn_once(
                _WARNED_BACKEND_ERRORS,
                f"keyring-get:{type(exc).__name__}",
                f"⚠️  keyring lookup failed: {type(exc).__name__}",
            )
            return None
    return None


def _keychain_write(backend: str, api_url: str, org_id: str, value: str) -> bool:
    account = _keychain_account(api_url, org_id)
    if backend == "macos-security":
        program = _resolve_keychain_program("security")
        if program is None:
            return False
        # `security` has no stdin password arm; keep the value out of all diagnostics.
        completed = _run_backend_command(
            [
                program,
                "add-generic-password",
                "-U",
                "-s",
                _OAUTH_SERVICE,
                "-a",
                account,
                "-w",
                value,
            ]
        )
        return completed is not None and completed.returncode == 0
    if backend == "secret-tool":
        program = _resolve_keychain_program("secret-tool")
        if program is None:
            return False
        completed = _run_backend_command(
            [
                program,
                "store",
                "--label",
                f"Tortoise OAuth ({org_id})",
                "service",
                _OAUTH_SERVICE,
                "account",
                account,
            ],
            input_data=value,
        )
        return completed is not None and completed.returncode == 0
    if backend == "keyring":
        keyring = _keyring_module()
        if keyring is None:
            return False
        try:
            keyring.set_password(_OAUTH_SERVICE, account, value)
            return True
        except Exception as exc:
            _warn_once(
                _WARNED_BACKEND_ERRORS,
                f"keyring-set:{type(exc).__name__}",
                f"⚠️  keyring save failed: {type(exc).__name__}",
            )
            return False
    return False


def _keychain_remove(backend: str, api_url: str, org_id: str) -> bool:
    account = _keychain_account(api_url, org_id)
    if backend == "macos-security":
        program = _resolve_keychain_program("security")
        if program is None:
            return False
        completed = _run_backend_command(
            [program, "delete-generic-password", "-s", _OAUTH_SERVICE, "-a", account]
        )
        return completed is not None and completed.returncode == 0
    if backend == "secret-tool":
        program = _resolve_keychain_program("secret-tool")
        if program is None:
            return False
        completed = _run_backend_command(
            [program, "clear", "service", _OAUTH_SERVICE, "account", account]
        )
        return completed is not None and completed.returncode == 0
    if backend == "keyring":
        keyring = _keyring_module()
        if keyring is None:
            return False
        try:
            keyring.delete_password(_OAUTH_SERVICE, account)
            return True
        except Exception as exc:
            _warn_once(
                _WARNED_BACKEND_ERRORS,
                f"keyring-delete:{type(exc).__name__}",
                f"⚠️  keyring delete failed: {type(exc).__name__}",
            )
            return False
    return False


def _decode_entry(value: str | None, api_url: str, org_id: str) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        raw = json.loads(value)
    except (ValueError, RecursionError):
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"keychain-json:{api_url}|{org_id}",
            f"⚠️  keychain entry for {api_url} / {org_id} is not valid JSON — ignoring it.",
        )
        return None
    return _coerce_record(raw, api_url, org_id)


def _load_record(
    api_url: str, org_id: str, resolved_backend: str
) -> dict[str, Any] | None:
    norm = normalize_api_url(api_url)
    org = _validate_org_id(org_id)
    if resolved_backend == "plaintext":
        entries = _load_plaintext_entries()
        if entries is None:
            return None
        raw = entries.get(_entry_key(norm, org))
        return _coerce_record(raw, norm, org)
    raw_value = _keychain_read(resolved_backend, norm, org)
    return _decode_entry(raw_value, norm, org)


def _persist_record(record: dict[str, Any], resolved_backend: str) -> None:
    if resolved_backend == "plaintext":
        lock_path = store_lock_path()
        if lock_path is None:
            raise CredentialStoreError("cannot resolve the user home directory")
        # Serialize read-modify-write across processes; two orgs saving concurrently
        # must not overwrite each other with a stale snapshot.
        with _refresh_file_lock(lock_path):
            entries = _load_plaintext_entries()
            if entries is None:
                raise CredentialStoreError(
                    "refusing to overwrite unreadable, corrupt, or unsafe OAuth store"
                )
            entries[_entry_key(record["api_url"], record["org_id"])] = record
            _save_plaintext_entries(entries)
        return
    payload = json.dumps(record, sort_keys=True)
    if not _keychain_write(
        resolved_backend, record["api_url"], record["org_id"], payload
    ):
        raise CredentialStoreError(
            f"failed to save OAuth token to {resolved_backend} keychain"
        )
    _remember_index(record)


def save_access_record(
    api_url: str,
    org_id: str,
    access_token: str,
    refresh_token: str | None = None,
    *,
    org_name: str | None = None,
    client_id: str | None = None,
    expires_at: float | None = None,
    scope: str | None = None,
    updated_at: float | None = None,
    backend: str | None = None,
    allow_plaintext_fallback: bool | None = None,
) -> dict[str, Any]:
    """Persist one OAuth record keyed by normalized ``api_url`` + ``org_id``."""
    norm = normalize_api_url(api_url)
    org = _validate_org_id(org_id)
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("access_token must be a non-empty string")
    if refresh_token is not None and not isinstance(refresh_token, str):
        raise ValueError("refresh_token must be a string or None")
    record: dict[str, Any] = {
        "api_url": norm,
        "org_id": org,
        "org_name": org_name,
        "client_id": client_id,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": expires_at,
        "scope": scope,
        "updated_at": time.time() if updated_at is None else updated_at,
    }
    resolved = _resolve_backend(backend, allow_plaintext_fallback)
    if resolved is None:
        raise CredentialStoreUnavailable(
            "no OS keychain available and plaintext fallback is disabled"
        )
    _persist_record(record, resolved)
    return record


def load_access_record(
    api_url: str,
    org_id: str,
    *,
    backend: str | None = None,
    allow_plaintext_fallback: bool | None = None,
) -> dict[str, Any] | None:
    """Load the stored OAuth record, or None when absent/unreadable/refused."""
    resolved = _resolve_backend(backend, allow_plaintext_fallback)
    if resolved is None:
        return None
    return _load_record(api_url, org_id, resolved)


def delete_access_record(
    api_url: str,
    org_id: str,
    *,
    backend: str | None = None,
    allow_plaintext_fallback: bool | None = None,
) -> bool:
    """Delete one stored OAuth record; returns whether an entry was removed."""
    norm = normalize_api_url(api_url)
    org = _validate_org_id(org_id)
    resolved = _resolve_backend(backend, allow_plaintext_fallback)
    if resolved is None:
        return False
    if resolved == "plaintext":
        lock_path = store_lock_path()
        if lock_path is None:
            return False
        with _refresh_file_lock(lock_path):
            entries = _load_plaintext_entries()
            if entries is None:
                return False
            key = _entry_key(norm, org)
            if key not in entries:
                return False
            entries.pop(key, None)
            _save_plaintext_entries(entries)
        return True
    if resolved == "macos-security":
        program = _resolve_keychain_program("security")
        if program is None:
            return False
        account = _keychain_account(norm, org)
        completed = _run_backend_command(
            [program, "delete-generic-password", "-s", _OAUTH_SERVICE,
             "-a", account]
        )
        if completed is None:
            return False
        if completed.returncode == 0:
            _forget_index(norm, org)
            return True
        if completed.returncode == 44:  # confirmed absent — safe to prune index
            _forget_index(norm, org)
        return False
    if resolved == "secret-tool":
        program = _resolve_keychain_program("secret-tool")
        if program is None:
            return False
        account = _keychain_account(norm, org)
        completed = _run_backend_command(
            [program, "clear", "service", _OAUTH_SERVICE, "account", account]
        )
        if completed is None:
            return False
        if completed.returncode == 0:
            _forget_index(norm, org)
            return True
        return False
    if resolved == "keyring":
        keyring = _keyring_module()
        if keyring is None:
            return False
        account = _keychain_account(norm, org)
        try:
            keyring.delete_password(_OAUTH_SERVICE, account)
        except Exception as exc:
            if type(exc).__name__ in ("PasswordDeleteError", "KeyError"):
                _forget_index(norm, org)
                return False
            _warn_once(
                _WARNED_BACKEND_ERRORS,
                f"keyring-delete:{type(exc).__name__}",
                f"⚠️  keyring delete failed: {type(exc).__name__}",
            )
            return False
        _forget_index(norm, org)
        return True
    deleted = _keychain_remove(resolved, norm, org)
    if deleted:
        _forget_index(norm, org)
    return deleted


def keychain_entry_status(
    api_url: str,
    org_id: str,
    *,
    backend: str | None = None,
) -> str:
    """Non-mutating keychain probe: 'present' | 'absent' | 'error' | 'unsupported'."""
    resolved = _resolve_backend(backend, None)
    if resolved in (None, "plaintext"):
        return "unsupported"
    norm = normalize_api_url(api_url)
    org = _validate_org_id(org_id)
    account = _keychain_account(norm, org)
    if resolved == "macos-security":
        program = _resolve_keychain_program("security")
        if program is None:
            return "error"
        completed = _run_backend_command(
            [program, "find-generic-password", "-s", _OAUTH_SERVICE,
             "-a", account, "-w"]
        )
        if completed is None:
            return "error"
        if completed.returncode == 0:
            return "present"
        if completed.returncode == 44:
            return "absent"
        return "error"
    if resolved == "secret-tool":
        program = _resolve_keychain_program("secret-tool")
        if program is None:
            return "error"
        completed = _run_backend_command(
            [program, "lookup", "service", _OAUTH_SERVICE, "account", account]
        )
        if completed is None:
            return "error"
        if completed.returncode == 0:
            return "present"
        if completed.returncode == 1:
            return "absent"
        return "error"
    if resolved == "keyring":
        keyring = _keyring_module()
        if keyring is None:
            return "error"
        try:
            value = keyring.get_password(_OAUTH_SERVICE, account)
        except Exception:
            return "error"
        return "present" if value is not None else "absent"
    return "error"


def plaintext_store_unreadable() -> bool:
    """True when a plaintext OAuth store EXISTS but cannot be read/parsed safely."""
    path = store_path()
    if path is None:
        return True
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return _load_plaintext_entries() is None


def list_stored_orgs(
    api_url: str | None = None,
    *,
    backend: str | None = None,
    allow_plaintext_fallback: bool | None = None,
) -> list[dict[str, Any]]:
    """List non-secret metadata for stored OAuth entries.

    Keychain CLIs expose no portable enumeration, so keychain-backed records are
    enumerated from the non-secret ``oauth-index.json`` metadata index; records
    are returned without access/refresh tokens.
    """
    resolved = _resolve_backend(backend, allow_plaintext_fallback)
    if resolved is None:
        return []
    wanted = normalize_api_url(api_url) if api_url is not None else None
    results: list[dict[str, Any]] = []
    if resolved != "plaintext":
        for value in _load_index().values():
            entry_api = value.get("api_url")
            entry_org = value.get("org_id")
            if not isinstance(entry_api, str) or not isinstance(entry_org, str):
                continue
            try:
                norm_api = normalize_api_url(entry_api)
            except ValueError:
                continue
            if wanted is not None and norm_api != wanted:
                continue
            results.append({
                "api_url": norm_api,
                "org_id": entry_org,
                "org_name": value.get("org_name"),
                "expires_at": value.get("expires_at"),
                "updated_at": value.get("updated_at"),
            })
        results.sort(key=lambda item: (item["api_url"], item["org_id"]))
        return results
    entries = _load_plaintext_entries()
    if entries is None:
        return []
    for value in entries.values():
        if not isinstance(value, dict):
            continue
        entry_api = value.get("api_url")
        entry_org = value.get("org_id")
        if not isinstance(entry_api, str) or not isinstance(entry_org, str):
            continue
        try:
            norm_api = normalize_api_url(entry_api)
        except ValueError:
            continue
        if wanted is not None and norm_api != wanted:
            continue
        results.append(
            {
                "api_url": norm_api,
                "org_id": entry_org,
                "org_name": value.get("org_name"),
                "expires_at": value.get("expires_at"),
                "updated_at": value.get("updated_at"),
            }
        )
    results.sort(key=lambda item: (item["api_url"], item["org_id"]))
    return results


# ---------------------------------------------------------------------------
# Refresh lock + rotation
# ---------------------------------------------------------------------------


def _is_symlink_path(path: Path) -> bool:
    try:
        return stat.S_ISLNK(path.lstat().st_mode)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _lock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _refresh_file_lock(lock_path: Path) -> Iterator[None]:
    directory = lock_path.parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)
    except OSError as exc:
        raise CredentialStoreError(
            f"cannot create refresh lock directory {directory}: {type(exc).__name__}"
        ) from None
    if _is_symlink_path(lock_path):
        raise CredentialStoreError(f"refusing symlink refresh lock: {lock_path}")
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise CredentialStoreError(
            f"cannot open refresh lock {lock_path}: {type(exc).__name__}"
        ) from None
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        _lock_fd(fd)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                _unlock_fd(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _record_is_fresh(entry: Mapping[str, Any], now: float, leeway_s: float) -> bool:
    if not entry.get("access_token"):
        return False
    expires_at = entry.get("expires_at")
    if expires_at is None:
        return False
    try:
        return float(expires_at) > now + leeway_s
    except (TypeError, ValueError):
        return False


def _clear_dead_refresh_token(
    api_url: str,
    org_id: str,
    entry: Mapping[str, Any] | None,
    resolved_backend: str,
    now: float,
) -> None:
    """Clear the refresh token while keeping any access token until it expires."""
    existing = dict(entry) if entry is not None else _load_record(api_url, org_id, resolved_backend)
    if not existing:
        return
    existing["api_url"] = api_url
    existing["org_id"] = org_id
    existing["refresh_token"] = None
    existing["updated_at"] = now
    try:
        _persist_record(existing, resolved_backend)
    except CredentialStoreError as exc:
        _warn(
            f"⚠️  could not clear invalid refresh token for {api_url} / {org_id}: "
            f"{type(exc).__name__}"
        )


def refresh_access_record_locked(
    api_url: str,
    org_id: str,
    refresher: Callable[[str | None], Mapping[str, Any]],
    *,
    leeway_s: float = 60.0,
    lock_path: Path | str | None = None,
    backend: str | None = None,
    allow_plaintext_fallback: bool | None = None,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Refresh an OAuth token under an inter-process lock.

    The stored entry is reread UNDER the lock, so a concurrent process that already
    rotated the token wins without a second refresh (RFC 9700 rotation: an old
    refresh token replayed after rotation is reuse, not a retry). Transient failures
    leave stored tokens untouched; ``invalid_grant`` clears the dead refresh token.
    """
    norm = normalize_api_url(api_url)
    org = _validate_org_id(org_id)
    resolved = _resolve_backend(backend, allow_plaintext_fallback)
    if resolved is None:
        raise CredentialStoreUnavailable(
            "no OS keychain available and plaintext fallback is disabled"
        )
    resolved_lock = Path(lock_path) if lock_path is not None else refresh_lock_path()
    if resolved_lock is None:
        raise CredentialStoreError("cannot resolve the user home directory")
    with _refresh_file_lock(resolved_lock):
        entry = _load_record(norm, org, resolved)
        now = now_fn()
        if entry is not None and _record_is_fresh(entry, now, leeway_s):
            return entry
        refresh_token = entry.get("refresh_token") if entry is not None else None
        try:
            result = refresher(refresh_token)
        except InvalidGrantError:
            _clear_dead_refresh_token(norm, org, entry, resolved, now_fn())
            raise
        except TransientRefreshError:
            raise
        if not isinstance(result, Mapping):
            raise RefreshError("refresher must return a mapping")
        error = result.get("error")
        if error:
            description = str(result.get("error_description") or error)
            if error == "invalid_grant":
                _clear_dead_refresh_token(norm, org, entry, resolved, now_fn())
                raise InvalidGrantError(description)
            raise TransientRefreshError(description)
        access_token = result.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise TransientRefreshError("refresher returned no access_token")
        new_refresh = result.get("refresh_token")
        if not isinstance(new_refresh, str) or not new_refresh:
            new_refresh = refresh_token
        expires_at = result.get("expires_at")
        if expires_at is None and result.get("expires_in") is not None:
            try:
                expires_at = now_fn() + float(result["expires_in"])
            except (TypeError, ValueError):
                expires_at = None
        rotated: dict[str, Any] = dict(entry) if entry is not None else {}
        rotated.update(
            {
                "api_url": norm,
                "org_id": org,
                "org_name": result.get("org_name", rotated.get("org_name")),
                "client_id": result.get("client_id", rotated.get("client_id")),
                "access_token": access_token,
                "refresh_token": new_refresh,
                "expires_at": expires_at,
                "scope": result.get("scope", rotated.get("scope")),
                "updated_at": now_fn(),
            }
        )
        _persist_record(rotated, resolved)
        return rotated


# ---------------------------------------------------------------------------
# Hardened credential_command runner
# ---------------------------------------------------------------------------


def _validate_argv(raw: Any) -> list[str] | None:
    if not isinstance(raw, list) or not raw:
        return None
    if not all(isinstance(item, str) for item in raw):
        return None
    if not raw[0].strip():
        return None
    if any("\x00" in item for item in raw):
        return None
    return list(raw)


def _warn_config(path: Path, key: str, message: str) -> None:
    _warn_once(_WARNED_STORE_ISSUES, f"config:{path}:{key}", message)


def load_credential_command_config() -> dict[str, Any]:
    """Read and validate ``~/.tortoise/config.json`` (user home only, never repo)."""
    path = credential_command_config_path()
    result: dict[str, Any] = {"orgs": {}}
    if path is None:
        _warn_no_home("the credential command config")
        return result
    try:
        st = path.lstat()
    except FileNotFoundError:
        return result
    except OSError:
        _warn_config(path, "<inspect>", f"⚠️  {path}: cannot inspect config — ignoring it.")
        return result
    if stat.S_ISLNK(st.st_mode):
        _warn_config(
            path,
            "<symlink>",
            f"⚠️  {path}: symlinked credential config refused — credential commands "
            "are read from the user-home file only.",
        )
        return result
    if not stat.S_ISREG(st.st_mode):
        _warn_config(path, "<not-regular>", f"⚠️  {path}: not a regular file — ignoring it.")
        return result
    if _is_git_tracked_store(path):
        _warn_tracked(path, "credential command config")
        return result
    _warn_if_readable(path)
    if st.st_size > _MAX_CONFIG_BYTES:
        _warn_config(path, "<oversized>", f"⚠️  {path}: config is too large — ignoring it.")
        return result
    try:
        raw = path.read_bytes()
        if len(raw) > _MAX_CONFIG_BYTES:
            raise ValueError("oversized")
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        _warn_config(path, "<malformed>", f"⚠️  {path}: malformed JSON — ignoring it.")
        return result
    if not isinstance(data, dict):
        _warn_config(path, "<schema>", f"⚠️  {path}: top-level JSON must be an object.")
        return result

    top = _validate_argv(data.get("credential_command"))
    if top is not None:
        result["credential_command"] = top
    elif data.get("credential_command") is not None:
        _warn_config(
            path,
            "credential_command",
            f"⚠️  {path}: credential_command must be a non-empty argv list of strings — "
            "ignoring it.",
        )

    orgs_raw = data.get("orgs")
    if isinstance(orgs_raw, dict):
        for org_id, org_cfg in orgs_raw.items():
            if not isinstance(org_id, str) or not org_id.strip():
                continue
            if not isinstance(org_cfg, dict):
                _warn_config(
                    path, f"orgs.{org_id}", f"⚠️  {path}: orgs.{org_id} must be an object."
                )
                continue
            argv = _validate_argv(org_cfg.get("credential_command"))
            if argv is not None:
                result["orgs"][org_id.strip()] = argv
            elif org_cfg.get("credential_command") is not None:
                _warn_config(
                    path,
                    f"orgs.{org_id}.credential_command",
                    f"⚠️  {path}: orgs.{org_id}.credential_command must be a non-empty "
                    "argv list of strings — ignoring it.",
                )
    elif orgs_raw is not None:
        _warn_config(path, "orgs", f"⚠️  {path}: 'orgs' must be an object — ignoring it.")
    return result


def credential_command_argv(org_id: str | None = None) -> list[str] | None:
    """Return the configured argv for ``org_id`` (org entry wins, else default)."""
    config = load_credential_command_config()
    if org_id is not None:
        lookup = org_id.strip() if isinstance(org_id, str) else org_id
        org_argv = config.get("orgs", {}).get(lookup)
        if isinstance(org_argv, list):
            return list(org_argv)
    top = config.get("credential_command")
    return list(top) if isinstance(top, list) else None


def _sanitize_path_env() -> str:
    """Drop empty, relative, and ``.``/``..`` PATH entries before executable lookup."""
    raw = os.environ.get("PATH", os.defpath)
    kept: list[str] = []
    for entry in raw.split(os.pathsep):
        if not entry or entry in (".", ".."):
            continue
        if not os.path.isabs(entry) or "\x00" in entry:
            continue
        if entry not in kept:
            kept.append(entry)
    return os.pathsep.join(kept)


def _in_system_bin_dir(path: Path) -> bool:
    candidate = Path(os.path.abspath(str(path)))
    for base in _TRUSTED_SYSTEM_EXEC_DIRS:
        base_path = Path(base)
        if candidate == base_path or base_path in candidate.parents:
            try:
                st = base_path.stat()
            except OSError:
                return False
            uid = os.getuid() if hasattr(os, "getuid") else -1
            if st.st_uid not in (0, uid):
                return False
            return not (st.st_mode & 0o002)
    return False


def _validate_executable_file(candidate: Path, original: str) -> Path:
    try:
        st = candidate.stat()
    except (OSError, RuntimeError):
        raise CredentialCommandError(
            f"credential_command executable not found: {original!r}"
        ) from None
    if not stat.S_ISREG(st.st_mode):
        raise CredentialCommandError(
            f"credential_command executable is not a regular file: {original!r}"
        )
    if not os.access(candidate, os.X_OK):
        raise CredentialCommandError(
            f"credential_command executable is not executable: {original!r}"
        )
    try:
        real = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        raise CredentialCommandError(
            f"credential_command executable cannot be resolved: {original!r}"
        ) from None
    for path in (Path(os.path.abspath(str(candidate))), real):
        if _in_a_git_work_tree(path.parent) and not _in_system_bin_dir(path):
            raise CredentialCommandError(
                f"credential_command executable {original!r} is inside a git work tree "
                "and not a trusted system binary — refused"
            )
    return candidate


def _resolve_executable(command: str) -> Path:
    if not command or "\x00" in command:
        raise CredentialCommandError("credential_command executable is empty or invalid")
    has_sep = os.sep in command or (os.altsep is not None and os.altsep in command)
    if has_sep:
        if not os.path.isabs(command):
            raise CredentialCommandError(
                f"relative credential_command executable refused: {command!r}"
            )
        return _validate_executable_file(Path(command), command)
    if command in (".", ".."):
        raise CredentialCommandError(f"invalid credential_command executable: {command!r}")
    sanitized_path = _sanitize_path_env()
    found = shutil.which(command, path=sanitized_path) if sanitized_path else None
    if not found:
        raise CredentialCommandError(
            f"credential_command executable not found on trusted PATH: {command!r}"
        )
    return _validate_executable_file(Path(found), command)


def _build_credential_command_env(home: Path) -> dict[str, str]:
    env: dict[str, str] = {"HOME": str(home)}
    sanitized_path = _sanitize_path_env()
    if sanitized_path:
        env["PATH"] = sanitized_path
    for key in (
        "LANG",
        "TERM",
        "SSH_AUTH_SOCK",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
        "SystemRoot",
    ):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    for key, value in os.environ.items():
        if key.startswith("OP_") or key.startswith("BWS_"):
            env[key] = value
    return env


def _kill_process_session(proc: subprocess.Popen[bytes]) -> None:
    """Kill the command's whole session so a descendant cannot hold our pipe."""
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()


def _execute_credential_command(argv: list[str]) -> str:
    resolved = _resolve_executable(argv[0])
    full_argv = [str(resolved), *argv[1:]]
    try:
        home = Path.home()
    except (RuntimeError, OSError):
        raise CredentialCommandError("cannot resolve user home directory") from None
    env = _build_credential_command_env(home)
    popen_kwargs: dict[str, Any] = {}
    if os.name == "posix":
        # Own session/process group so a timeout kills descendants holding stdout.
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            full_argv,
            shell=False,
            cwd=str(home),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            **popen_kwargs,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise CredentialCommandError(
            f"credential_command failed to start: {type(exc).__name__}"
        ) from None
    stdout_data = bytearray()
    overflow = threading.Event()
    read_done = threading.Event()

    def _reader() -> None:
        # Bound memory while the child writes: stop at limit+1, close the pipe.
        try:
            stream = proc.stdout
            if stream is None:
                overflow.set()
                return
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                if len(stdout_data) + len(chunk) > _MAX_SECRET_STDOUT_BYTES:
                    overflow.set()
                    break
                stdout_data.extend(chunk)
        except (OSError, ValueError):
            overflow.set()
        finally:
            read_done.set()
            with contextlib.suppress(OSError):
                if proc.stdout is not None:
                    proc.stdout.close()

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    deadline = time.monotonic() + _CREDENTIAL_COMMAND_TIMEOUT_S
    timed_out = False
    drain_deadline: float | None = None
    try:
        while True:
            if overflow.is_set():
                _kill_process_session(proc)
                break
            exited = proc.poll() is not None
            if exited and read_done.is_set():
                break
            if exited:
                # The child is gone but something still holds the stdout pipe;
                # give the reader a short drain window, then kill the session.
                if drain_deadline is None:
                    drain_deadline = time.monotonic() + _PIPE_DRAIN_GRACE_S
                elif time.monotonic() >= drain_deadline:
                    _kill_process_session(proc)
                    break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_process_session(proc)
                break
            if not exited:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=0.05)
            else:
                read_done.wait(timeout=0.05)
        with contextlib.suppress(OSError):
            proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_session(proc)
        with contextlib.suppress(OSError):
            proc.wait(timeout=2.0)
    finally:
        # Only signal the session while something is still holding the pipe:
        # the reader thread owns proc.stdout.close(), so the main thread never
        # blocks on the BufferedReader lock it holds.
        if not read_done.is_set():
            _kill_process_session(proc)
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=2.0)
        reader.join(timeout=2.0)
    if timed_out:
        raise CredentialCommandError(
            f"credential_command timed out after {_CREDENTIAL_COMMAND_TIMEOUT_S:g}s"
        )
    if overflow.is_set():
        raise CredentialCommandError("credential_command output exceeded 64 KiB limit")
    if proc.returncode != 0:
        raise CredentialCommandError(
            f"credential_command exited with status {proc.returncode}"
        )
    raw = bytes(stdout_data)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise CredentialCommandError(
            "credential_command output is not valid UTF-8"
        ) from None
    text = _strip_one_trailing_newline(text)
    if not text:
        raise CredentialCommandError("credential_command produced an empty secret")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise CredentialCommandError(
            "credential_command produced a multi-line or control-character secret"
        )
    return text


def invalidate_credential_command(org_id: str | None = None) -> None:
    """Clear the credential_command cache (all orgs, or one org)."""
    with _CREDENTIAL_COMMAND_CACHE_LOCK:
        if org_id is None:
            _CREDENTIAL_COMMAND_CACHE.clear()
            return
        key_org = (
            org_id.strip()
            if isinstance(org_id, str) and org_id.strip()
            else _DEFAULT_ORG_CACHE_KEY
        )
        for key in [key for key in _CREDENTIAL_COMMAND_CACHE if key[0] == key_org]:
            _CREDENTIAL_COMMAND_CACHE.pop(key, None)


def resolve_credential_command(
    org_id: str | None = None, *, now: float | None = None
) -> str | None:
    """Resolve (and cache for 5 minutes) the secret from the configured command.

    ``org_id`` only selects a config entry; it is never interpolated into argv, and
    nothing from a repo-controlled ``.tortoise.json`` is ever placed in the command.
    """
    argv = credential_command_argv(org_id)
    if argv is None:
        return None
    cache_org = (
        org_id.strip()
        if isinstance(org_id, str) and org_id.strip()
        else _DEFAULT_ORG_CACHE_KEY
    )
    cache_key = (cache_org, tuple(argv))
    current = time.time() if now is None else now
    with _CREDENTIAL_COMMAND_CACHE_LOCK:
        cached = _CREDENTIAL_COMMAND_CACHE.get(cache_key)
        if cached is not None:
            value, stored_at = cached
            if current - stored_at < CREDENTIAL_COMMAND_TTL_S:
                return value
            _CREDENTIAL_COMMAND_CACHE.pop(cache_key, None)
    value = _execute_credential_command(argv)
    with _CREDENTIAL_COMMAND_CACHE_LOCK:
        _CREDENTIAL_COMMAND_CACHE[cache_key] = (value, current)
    return value


#: Convenience alias for Wave 3 call sites.
run_credential_command = resolve_credential_command


# ---------------------------------------------------------------------------
# Local checkout trust store
# ---------------------------------------------------------------------------


def _canonical_trust_key(root: str | Path) -> str | None:
    try:
        path = Path(root).expanduser()
    except (RuntimeError, OSError, TypeError, ValueError):
        return None
    try:
        if not path.is_absolute():
            path = Path.cwd() / path
        return str(path.resolve(strict=False))
    except (OSError, RuntimeError):
        return None


def _read_trust_store() -> tuple[str, dict[str, str] | None]:
    path = trust_store_path()
    if path is None:
        _warn_no_home("the trusted-project store")
        return "unsafe", None
    try:
        st = path.lstat()
    except FileNotFoundError:
        return "absent", {}
    except OSError:
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"trust-inspect:{path}",
            f"⚠️  {path}: cannot inspect trust store — refusing to trust any project.",
        )
        return "unsafe", None
    if stat.S_ISLNK(st.st_mode):
        _warn_symlink(path, "trusted-project")
        return "unsafe", None
    if not stat.S_ISREG(st.st_mode):
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"trust-regular:{path}",
            f"⚠️  {path}: not a regular file — refusing to trust any project.",
        )
        return "unsafe", None
    if _is_git_tracked_store(path):
        _warn_tracked(path, "trusted-project")
        return "unsafe", None
    _warn_if_readable(path)
    if st.st_size > _MAX_STORE_BYTES:
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"trust-size:{path}",
            f"⚠️  {path}: trust store is too large — refusing to trust any project.",
        )
        return "invalid", None
    try:
        raw = path.read_bytes()
        if len(raw) > _MAX_STORE_BYTES:
            raise ValueError("oversized")
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"trust-json:{path}",
            f"⚠️  {path}: corrupt trust store — refusing to trust any project.",
        )
        return "invalid", None
    if not isinstance(data, dict) or data.get("version") != _TRUST_VERSION:
        _warn_once(
            _WARNED_STORE_ISSUES,
            f"trust-version:{path}",
            f"⚠️  {path}: unsupported trust store version — refusing to trust any project.",
        )
        return "invalid", None
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return "invalid", None
    clean = {
        key: value
        for key, value in projects.items()
        if isinstance(key, str) and key and isinstance(value, str) and value
    }
    return "ok", clean


def trust_project(root: str | Path, org_id: str) -> None:
    """Bind ``root`` to ``org_id`` in the user-owned trust store."""
    key = _canonical_trust_key(root)
    if key is None:
        raise ValueError("root must be a valid path")
    if not isinstance(org_id, str) or not org_id.strip():
        raise ValueError("org_id must be a non-empty string")
    path = trust_store_path()
    if path is None:
        raise CredentialStoreError("cannot resolve the user home directory")
    _assert_writable_store(path, "trusted-project")
    status, projects = _read_trust_store()
    if status == "unsafe":
        raise CredentialStoreError(f"refusing unsafe trust store: {path}")
    if status == "invalid":
        raise CredentialStoreError(f"trust store is corrupt or unreadable: {path}")
    updated = dict(projects or {})
    updated[key] = org_id.strip()
    _atomic_write_private(
        path,
        json.dumps({"version": _TRUST_VERSION, "projects": updated}, indent=2, sort_keys=True)
        + "\n",
    )


def untrust_project(root: str | Path) -> bool:
    """Remove ``root`` from the trust store; returns whether an entry existed."""
    key = _canonical_trust_key(root)
    if key is None:
        return False
    path = trust_store_path()
    if path is None:
        return False
    _assert_writable_store(path, "trusted-project")
    status, projects = _read_trust_store()
    if status != "ok" or projects is None or key not in projects:
        return False
    updated = dict(projects)
    updated.pop(key, None)
    _atomic_write_private(
        path,
        json.dumps({"version": _TRUST_VERSION, "projects": updated}, indent=2, sort_keys=True)
        + "\n",
    )
    return True


def project_org_for(root: str | Path) -> str | None:
    """Return the trusted org id for ``root``, or None (fail-closed)."""
    key = _canonical_trust_key(root)
    if key is None:
        return None
    status, projects = _read_trust_store()
    if status != "ok" or not projects:
        return None
    value = projects.get(key)
    return value if isinstance(value, str) and value else None


def project_org_matches(root: str | Path, org_id: str) -> bool:
    """Whether ``root`` is explicitly trusted for exactly ``org_id``."""
    if not isinstance(org_id, str) or not org_id.strip():
        return False
    return project_org_for(root) == org_id.strip()


# Compatibility aliases for the Wave 1B public names.
oauth_store_path = store_path
oauth_index_path = index_path
oauth_store_lock_path = store_lock_path
save_oauth_token = save_access_record
load_oauth_token = load_access_record
delete_oauth_token = delete_access_record
oauth_plaintext_store_unreadable = plaintext_store_unreadable
list_oauth_orgs = list_stored_orgs
refresh_oauth_token_locked = refresh_access_record_locked
trusted_org_for = project_org_for
is_project_org_trusted = project_org_matches
