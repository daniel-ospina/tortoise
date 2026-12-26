"""Local settings plane for automatic memory injection and per-harness capture (#15816).

Precedence (strict, server ceiling always wins on top of this local plane):
    1. Universal env kill switch: ``TORTOISE_INJECT`` falsy (0/false/no/off) or
       ``TORTOISE_VOLUNTEER_DISABLE`` truthy (1/true/yes/on) -> forces mode="off".
    2. User settings (``~/.tortoise/settings.json``):
       - ``inject`` user defaults (mode, sensitivity, min_confidence, max_pointers, visibility)
       - ``inject.harnesses.<harness>`` per-harness overrides
       - ``capture.harnesses.<harness>`` per-harness capture toggle (decoupled from inject)
    3. Project settings (``<repo>/.tortoise-settings.json``) — STRICTLY RESTRICT-ONLY:
       - Can only NARROW ``mode`` via 2-bit bitwise AND (``both=3, per-turn=2,
         session-start=1, off=0``)
       - Can only RAISE ``min_confidence`` (``max``)
       - Can only LOWER ``max_pointers`` (``min``)
       - ``visibility`` is USER-ONLY (ignored in repo files)
       - NEVER supplies credentials, URLs, or commands (OWASP ASI06 / #2369)
       - Bounded to git repo root (``.git`` dir or file); outside git, checks cwd only
       - Rejects symlink escapes outside boundary, FIFOs/special files, >64 KiB,
         NaN/Infinity, booleans-as-numbers, and pathological nesting.

ONE atomic writer for ``~/.tortoise/settings.json`` serves both ``tortoise inject``
and ``tortoise record`` / capture installers so neither can clobber the other.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import stat
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tortoise.env_truthy import FALSY, is_truthy

SETTINGS_VERSION = 1

VALID_MODES: tuple[str, ...] = ("off", "session-start", "per-turn", "both")
MODE_BITS: dict[str, int] = {
    "off": 0,
    "session-start": 1,
    "per-turn": 2,
    "both": 3,
}
BITS_TO_MODE: dict[int, str] = {v: k for k, v in MODE_BITS.items()}

SENSITIVITY_PRESETS: dict[str, dict[str, float | int]] = {
    "quiet": {"min_confidence": 0.85, "max_pointers": 1},
    "balanced": {"min_confidence": 0.70, "max_pointers": 3},
}
VALID_SENSITIVITIES: tuple[str, ...] = ("quiet", "balanced")

VALID_VISIBILITIES: tuple[str, ...] = ("silent", "marker")
MARKER_SUPPORTED_HARNESSES: frozenset[str] = frozenset({"claude", "pi", "antigravity", "gemini"})

DEFAULT_MODE = "both"
DEFAULT_SENSITIVITY = "balanced"
DEFAULT_MIN_CONFIDENCE = 0.70
DEFAULT_MAX_POINTERS = 3
DEFAULT_VISIBILITY = "silent"

REPO_SETTINGS_FILENAME = ".tortoise-settings.json"
MAX_REPO_SETTINGS_BYTES = 65536  # 64 KiB
ALLOWED_REPO_TOP_KEYS: frozenset[str] = frozenset({"version", "inject"})
ALLOWED_REPO_INJECT_KEYS: frozenset[str] = frozenset(
    {"mode", "sensitivity", "min_confidence", "max_pointers"}
)

HARNESS_ALIASES: dict[str, str] = {
    "claude-code": "claude",
    "gemini-cli": "gemini",
}


def canonical_harness(harness: str | None) -> str | None:
    """Normalize harness aliases (e.g. ``claude-code`` -> ``claude``)."""
    if not harness or not isinstance(harness, str):
        return None
    norm = harness.strip().lower()
    if not norm:
        return None
    return HARNESS_ALIASES.get(norm, norm)


def default_settings_path() -> Path:
    """Canonical user settings path: ``~/.tortoise/settings.json``."""
    return Path.home() / ".tortoise" / "settings.json"


def env_inject_disabled(
    env: dict[str, str] | None = None,
) -> tuple[bool, str | None]:
    """Check universal kill switch env vars.

    Returns ``(True, var_name)`` if disabled, else ``(False, None)``.
    ``TORTOISE_INJECT`` falsy (0/false/no/off) OR ``TORTOISE_VOLUNTEER_DISABLE``
    truthy (1/true/yes/on) disables all automatic injection.
    """
    src = os.environ if env is None else env
    raw_inject = src.get("TORTOISE_INJECT")
    if raw_inject is not None and str(raw_inject).strip().lower() in FALSY:
        return (True, "TORTOISE_INJECT")
    raw_vol = src.get("TORTOISE_VOLUNTEER_DISABLE")
    if is_truthy(raw_vol):
        return (True, "TORTOISE_VOLUNTEER_DISABLE")
    return (False, None)


def _reject_json_constant(constant: str) -> Any:
    raise ValueError(f"Non-standard JSON constant rejected: {constant}")


def _read_json_file_safe(
    path: Path,
    *,
    max_bytes: int | None = None,
    nofollow: bool = False,
) -> dict[str, Any] | None:
    """Safely read a regular JSON object file (rejecting FIFOs, oversize, NaN/Inf).

    When ``nofollow=True``, refuses symlink targets via ``os.O_NOFOLLOW`` (and
    pre-checks ``path.is_symlink()`` on platforms lacking ``O_NOFOLLOW``).
    """
    if nofollow:
        try:
            if path.is_symlink():
                return None
        except OSError:
            return None
    flags = os.O_RDONLY
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if nofollow and hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if max_bytes is not None and st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        limit = (max_bytes + 1) if max_bytes is not None else None
        while True:
            to_read = 8192 if limit is None else min(8192, limit - total)
            if to_read <= 0:
                break
            chunk = os.read(fd, to_read)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                return None
        raw = b"".join(chunks).decode("utf-8")
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    return data if isinstance(data, dict) else None


def _find_git_root(start: Path) -> Path | None:
    """Nearest ancestor (inclusive) carrying a ``.git`` dir or file, or None."""
    cur = start
    while True:
        git_marker = cur / ".git"
        try:
            if git_marker.exists():
                return cur
        except OSError:
            return None
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def find_repo_settings_path(cwd: Path | str | None = None) -> Path | None:
    """Locate ``.tortoise-settings.json`` bounded by git root (or cwd outside git).

    Refuses symlinks whose resolved target escapes the boundary directory.
    """
    try:
        start = Path(cwd if cwd is not None else Path.cwd()).resolve()
    except OSError:
        return None
    if not start.is_dir():
        return None
    git_root = _find_git_root(start)
    boundary = git_root.resolve() if git_root is not None else start

    cur = start
    while True:
        candidate = cur / REPO_SETTINGS_FILENAME
        try:
            if candidate.exists() or candidate.is_symlink():
                resolved = candidate.resolve()
                if not resolved.is_relative_to(boundary):
                    return None
                return resolved
        except OSError:
            return None
        if cur == boundary:
            return None
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def _valid_mode(v: Any) -> str | None:
    if isinstance(v, str) and v in MODE_BITS:
        return v
    return None


def _valid_sensitivity(v: Any) -> str | None:
    if isinstance(v, str) and v in SENSITIVITY_PRESETS:
        return v
    return None


def _valid_confidence(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    if not math.isfinite(f) or f < 0.0 or f > 1.0:
        return None
    return f


def _valid_max_pointers(v: Any) -> int | None:
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    if v < 1 or v > 5:
        return None
    return v


def _valid_visibility(v: Any) -> str | None:
    if isinstance(v, str) and v in VALID_VISIBILITIES:
        return v
    return None


def _apply_user_layer(
    layer: dict[str, Any],
    state: dict[str, Any],
) -> None:
    """Apply a trusted user settings layer (defaults or per-harness override)."""
    mode = _valid_mode(layer.get("mode"))
    if mode is not None:
        state["mode"] = mode

    sens = _valid_sensitivity(layer.get("sensitivity"))
    if sens is not None:
        preset = SENSITIVITY_PRESETS[sens]
        state["min_confidence"] = float(preset["min_confidence"])
        state["max_pointers"] = int(preset["max_pointers"])

    mc = _valid_confidence(layer.get("min_confidence"))
    if mc is not None:
        state["min_confidence"] = mc

    mp = _valid_max_pointers(layer.get("max_pointers"))
    if mp is not None:
        state["max_pointers"] = mp

    vis = _valid_visibility(layer.get("visibility"))
    if vis is not None:
        state["visibility"] = vis


def _apply_repo_restrict_layer(
    repo_doc: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Apply untrusted repo settings monotonically (restrict-only).

    Returns True iff any restriction tightened the effective state.
    Unknown top-level or inject keys (including ``visibility``, ``api_url``,
    ``api_key``, ``command``, ``harnesses``, ``capture``) are strictly ignored.
    """
    inject_raw = repo_doc.get("inject")
    if not isinstance(inject_raw, dict):
        return False

    # Filter strictly to the allowlist so untrusted keys can never leak in.
    inject = {k: v for k, v in inject_raw.items() if k in ALLOWED_REPO_INJECT_KEYS}
    restricted = False

    repo_mode = _valid_mode(inject.get("mode"))
    if repo_mode is not None:
        narrowed_bits = MODE_BITS[state["mode"]] & MODE_BITS[repo_mode]
        narrowed_mode = BITS_TO_MODE[narrowed_bits]
        if narrowed_mode != state["mode"]:
            state["mode"] = narrowed_mode
            restricted = True

    repo_mc: float | None = None
    repo_mp: int | None = None
    repo_sens = _valid_sensitivity(inject.get("sensitivity"))
    if repo_sens is not None:
        preset = SENSITIVITY_PRESETS[repo_sens]
        repo_mc = float(preset["min_confidence"])
        repo_mp = int(preset["max_pointers"])

    explicit_mc = _valid_confidence(inject.get("min_confidence"))
    if explicit_mc is not None:
        repo_mc = max(repo_mc, explicit_mc) if repo_mc is not None else explicit_mc

    explicit_mp = _valid_max_pointers(inject.get("max_pointers"))
    if explicit_mp is not None:
        repo_mp = min(repo_mp, explicit_mp) if repo_mp is not None else explicit_mp

    if repo_mc is not None and repo_mc > state["min_confidence"]:
        state["min_confidence"] = repo_mc
        restricted = True

    if repo_mp is not None and repo_mp < state["max_pointers"]:
        state["max_pointers"] = repo_mp
        restricted = True

    return restricted


def _infer_sensitivity_label(min_confidence: float, max_pointers: int) -> str:
    for name, preset in SENSITIVITY_PRESETS.items():
        if (
            abs(min_confidence - float(preset["min_confidence"])) < 1e-9
            and max_pointers == int(preset["max_pointers"])
        ):
            return name
    return "custom"


@dataclass(frozen=True)
class ResolvedInjectSettings:
    mode: str
    min_confidence: float
    max_pointers: int
    visibility: str
    sensitivity: str
    harness: str | None = None
    disabled_by_env: str | None = None
    repo_restricted: bool = False
    user_settings_path: str | None = None
    repo_settings_path: str | None = None

    @property
    def allows_session_start(self) -> bool:
        return bool(MODE_BITS[self.mode] & 1)

    @property
    def allows_per_turn(self) -> bool:
        return bool(MODE_BITS[self.mode] & 2)

    @property
    def effective_visibility(self) -> str:
        if self.visibility != "marker":
            return "silent"
        if self.harness and self.harness in MARKER_SUPPORTED_HARNESSES:
            return "marker"
        return "silent"

    @property
    def visibility_note(self) -> str:
        if self.visibility == "marker" and self.harness and self.harness not in MARKER_SUPPORTED_HARNESSES:
            return "marker (not supported by harness; runs silent)"
        return self.visibility

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "sensitivity": self.sensitivity,
            "min_confidence": self.min_confidence,
            "max_pointers": self.max_pointers,
            "visibility": self.visibility,
            "effective_visibility": self.effective_visibility,
            "visibility_note": self.visibility_note,
            "harness": self.harness,
            "allows_session_start": self.allows_session_start,
            "allows_per_turn": self.allows_per_turn,
            "disabled_by_env": self.disabled_by_env,
            "repo_restricted": self.repo_restricted,
            "user_settings_path": self.user_settings_path,
            "repo_settings_path": self.repo_settings_path,
        }


def resolve_inject_settings(
    harness: str | None = None,
    cwd: Path | str | None = None,
    *,
    env: dict[str, str] | None = None,
    settings_path: Path | None = None,
    repo_settings_path: Path | None = None,
    user_settings: dict[str, Any] | None = None,
    repo_settings: dict[str, Any] | None = None,
) -> ResolvedInjectSettings:
    """Resolve effective local automatic memory injection settings.

    Accepts optional pre-parsed ``user_settings`` / ``repo_settings`` dicts for
    pure evaluation (golden vector tests) or reads from disk.
    """
    norm_harness = canonical_harness(harness)

    state: dict[str, Any] = {
        "mode": DEFAULT_MODE,
        "min_confidence": DEFAULT_MIN_CONFIDENCE,
        "max_pointers": DEFAULT_MAX_POINTERS,
        "visibility": DEFAULT_VISIBILITY,
    }

    # 1. User settings (~/.tortoise/settings.json)
    resolved_user_path: str | None = None
    if user_settings is None:
        sp = settings_path if settings_path is not None else default_settings_path()
        user_doc = _read_json_file_safe(sp)
        if user_doc is not None:
            resolved_user_path = str(sp)
    else:
        user_doc = user_settings if isinstance(user_settings, dict) else None

    if user_doc is not None:
        inject_section = user_doc.get("inject")
        if isinstance(inject_section, dict):
            _apply_user_layer(inject_section, state)
            if norm_harness is not None:
                harnesses_map = inject_section.get("harnesses")
                if isinstance(harnesses_map, dict):
                    h_override = harnesses_map.get(norm_harness)
                    if isinstance(h_override, dict):
                        _apply_user_layer(h_override, state)

    # 2. Repo settings (<repo>/.tortoise-settings.json) — strictly restrict-only
    resolved_repo_path: str | None = None
    if repo_settings is None:
        rp = repo_settings_path if repo_settings_path is not None else find_repo_settings_path(cwd)
        repo_doc = (
            _read_json_file_safe(rp, max_bytes=MAX_REPO_SETTINGS_BYTES)
            if rp is not None
            else None
        )
        if repo_doc is not None and rp is not None:
            resolved_repo_path = str(rp)
    else:
        repo_doc = repo_settings if isinstance(repo_settings, dict) else None

    repo_restricted = False
    if repo_doc is not None:
        repo_restricted = _apply_repo_restrict_layer(repo_doc, state)

    # 3. Env kill switch (highest local priority)
    disabled, disabled_var = env_inject_disabled(env)
    if disabled:
        state["mode"] = "off"

    sens_label = _infer_sensitivity_label(state["min_confidence"], state["max_pointers"])
    return ResolvedInjectSettings(
        mode=state["mode"],
        min_confidence=state["min_confidence"],
        max_pointers=state["max_pointers"],
        visibility=state["visibility"],
        sensitivity=sens_label,
        harness=norm_harness,
        disabled_by_env=disabled_var,
        repo_restricted=repo_restricted,
        user_settings_path=resolved_user_path,
        repo_settings_path=resolved_repo_path,
    )


# ── Single atomic writer for ~/.tortoise/settings.json ───────────────────────


def read_user_settings(settings_path: Path | None = None) -> dict[str, Any]:
    """Read ``~/.tortoise/settings.json`` (returning ``{}`` when absent/corrupt)."""
    sp = settings_path if settings_path is not None else default_settings_path()
    doc = _read_json_file_safe(sp)
    return dict(doc) if isinstance(doc, dict) else {}


def _verify_real_owned_dir(directory: Path) -> None:
    """Ensure ``directory`` is a real, non-symlink directory owned by the current user."""
    if directory.is_symlink():
        raise OSError(f"Refusing symlink directory: {directory}")
    st = os.lstat(str(directory))
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"Expected directory at: {directory}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise OSError(f"Directory owner mismatch at: {directory}")


def _write_json_file_atomic(
    path: Path,
    payload: dict[str, Any],
    *,
    require_real_dir: bool = False,
    compact: bool = False,
) -> Path:
    """Atomically write a JSON object file (dir 0700, file 0600, flush+fsync+replace).

    Shared single atomic JSON writer for ``inject_settings`` and
    ``inject_continuity`` (#15948).
    """
    parent = path.parent
    if require_real_dir and parent.exists():
        _verify_real_owned_dir(parent)
    parent.mkdir(parents=True, exist_ok=True)
    if require_real_dir:
        _verify_real_owned_dir(parent)
    with contextlib.suppress(OSError):
        os.chmod(parent, 0o700)
    if require_real_dir:
        try:
            if path.is_symlink():
                raise OSError(f"Refusing to replace symlink target: {path}")
        except OSError:
            raise
    now = time.time()
    for stale in parent.glob(f"{path.name}.tmp-*"):
        try:
            if now - stale.stat().st_mtime > 3600:
                stale.unlink()
        except OSError:
            pass
    tmp_path = parent / f"{path.name}.tmp-{uuid.uuid4().hex}"
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), open_flags, 0o600)
    try:
        serialized = (
            json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"
            if compact
            else json.dumps(payload, indent=2, sort_keys=True) + "\n"
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return path


def write_user_settings(
    data: dict[str, Any],
    settings_path: Path | None = None,
) -> Path:
    """Atomically write ``~/.tortoise/settings.json`` (dir 0700, file 0600)."""
    sp = settings_path if settings_path is not None else default_settings_path()
    payload = dict(data)
    payload.setdefault("version", SETTINGS_VERSION)
    return _write_json_file_atomic(sp, payload, require_real_dir=False, compact=False)


def update_user_settings(
    mutator: Callable[[dict[str, Any]], None],
    settings_path: Path | None = None,
) -> Path:
    """Read-modify-write ``~/.tortoise/settings.json`` preserving sibling sections."""
    doc = read_user_settings(settings_path)
    mutator(doc)
    return write_user_settings(doc, settings_path)


def get_capture_enabled(
    harness: str,
    *,
    settings_path: Path | None = None,
    default: bool = True,
) -> bool:
    """Read ``capture.harnesses.<harness>`` from ``~/.tortoise/settings.json``."""
    norm = canonical_harness(harness)
    if not norm:
        return default
    doc = read_user_settings(settings_path)
    cap = doc.get("capture")
    if not isinstance(cap, dict):
        return default
    harnesses = cap.get("harnesses")
    if not isinstance(harnesses, dict):
        return default
    val = harnesses.get(norm)
    return val if isinstance(val, bool) else default


def set_capture_enabled(
    harness: str,
    enabled: bool,
    *,
    settings_path: Path | None = None,
) -> Path:
    """Set ``capture.harnesses.<harness>`` without disturbing ``inject``."""
    norm = canonical_harness(harness)
    if not norm:
        raise ValueError(f"Invalid harness name: {harness!r}")

    def _mutate(doc: dict[str, Any]) -> None:
        cap = doc.get("capture")
        if not isinstance(cap, dict):
            cap = {}
            doc["capture"] = cap
        harnesses = cap.get("harnesses")
        if not isinstance(harnesses, dict):
            harnesses = {}
            cap["harnesses"] = harnesses
        harnesses[norm] = bool(enabled)

    return update_user_settings(_mutate, settings_path)


def set_inject_settings(
    *,
    harness: str | None = None,
    mode: str | None = None,
    sensitivity: str | None = None,
    min_confidence: float | None = None,
    max_pointers: int | None = None,
    visibility: str | None = None,
    reset: bool = False,
    settings_path: Path | None = None,
) -> Path:
    """Update ``inject`` (or ``inject.harnesses.<h>``) without disturbing ``capture``."""
    norm = canonical_harness(harness) if harness is not None else None
    if mode is not None and _valid_mode(mode) is None:
        raise ValueError(f"Invalid mode {mode!r}; choose from {', '.join(VALID_MODES)}")
    if sensitivity is not None and _valid_sensitivity(sensitivity) is None:
        raise ValueError(
            f"Invalid sensitivity {sensitivity!r}; choose from {', '.join(VALID_SENSITIVITIES)}"
        )
    if min_confidence is not None and _valid_confidence(min_confidence) is None:
        raise ValueError("min_confidence must be a finite number between 0.0 and 1.0")
    if max_pointers is not None and _valid_max_pointers(max_pointers) is None:
        raise ValueError("max_pointers must be an integer between 1 and 5")
    if visibility is not None and _valid_visibility(visibility) is None:
        raise ValueError(
            f"Invalid visibility {visibility!r}; choose from {', '.join(VALID_VISIBILITIES)}"
        )

    def _mutate(doc: dict[str, Any]) -> None:
        inject = doc.get("inject")
        if not isinstance(inject, dict):
            inject = {}
            doc["inject"] = inject
        if reset:
            if norm is not None:
                harnesses = inject.get("harnesses")
                if isinstance(harnesses, dict):
                    harnesses.pop(norm, None)
            else:
                preserved_harnesses = inject.get("harnesses")
                inject.clear()
                if isinstance(preserved_harnesses, dict) and preserved_harnesses:
                    inject["harnesses"] = preserved_harnesses
            return

        if norm is not None:
            harnesses = inject.get("harnesses")
            if not isinstance(harnesses, dict):
                harnesses = {}
                inject["harnesses"] = harnesses
            target = harnesses.get(norm)
            if not isinstance(target, dict):
                target = {}
                harnesses[norm] = target
        else:
            target = inject

        if mode is not None:
            target["mode"] = mode
        if sensitivity is not None:
            target["sensitivity"] = sensitivity
            # Clear stale raw overrides at this same scope when choosing a preset
            # unless raw overrides were also explicitly passed in this call.
            if min_confidence is None:
                target.pop("min_confidence", None)
            if max_pointers is None:
                target.pop("max_pointers", None)
        if min_confidence is not None:
            target["min_confidence"] = float(min_confidence)
        if max_pointers is not None:
            target["max_pointers"] = int(max_pointers)
        if visibility is not None:
            target["visibility"] = visibility

    return update_user_settings(_mutate, settings_path)
