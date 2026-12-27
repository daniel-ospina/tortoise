#!/usr/bin/env bash
# tortoise-hook-version: 14
# Tortoise mid-turn memory injection for Cursor — postToolUse hook (#8109).
#
# Verified against cursor.com/docs/agent/hooks:
#   - Input (stdin JSON): {session_id, transcript_path, cwd, hook_event_name,
#     tool_name, tool_input, tool_output}
#   - Output (stdout JSON): {"additional_context": "<text>"} (EXACT single
#     snake_case key; Cursor's validator rejects unknown sibling keys)
#
# Noise-budget controls (answering #8109's open questions):
#   1. Self-referential tool filter: skips `tortoise_*` / `mcp_tortoise_*` tools.
#   2. Minimum signal gate: skips empty/trivial tool inputs/outputs (<24 chars).
#   3. Per-session cooldown (default 30s), hard per-session cap (default 3
#      injections), and signal-hash dedupe stored in 0600 JSON under
#      `$TORTOISE_CURSOR_POST_TOOL_STATE_DIR` (default `~/.tortoise/cursor-post-tool/`).
#   4. Elevated confidence floor (`min_confidence=0.80`, `max_pointers=2`) plus
#      cross-turn continuity (`session_id` forwarded to `tortoise volunteer`).
#
# Fail-open contract: any error, kill switch (`TORTOISE_INJECT=0` or
# `TORTOISE_VOLUNTEER_DISABLE=1`), throttle hit, or empty reflex result emits
# NOTHING on stdout and exits 0.
set -euo pipefail

# 0ms kill-switch fast-path (#15816).
case "${TORTOISE_INJECT:-}" in
  0|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]|[Oo][Ff][Ff]) exit 0 ;;
esac
case "${TORTOISE_VOLUNTEER_DISABLE:-}" in
  1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn]) exit 0 ;;
esac

# ── Interpreter guard (#4848) ─────────────────────────────────────────────
_TORTOISE_MIN_PY="3.12"

_tortoise_py_qualifies() {
  if [ -z "${1:-}" ] || [ ! -x "$1" ]; then
    return 1
  fi
  "$1" -c 'import sys
raise SystemExit(0 if sys.version_info >= tuple(int(p) for p in sys.argv[1].split(".")) else 1)' \
    "$_TORTOISE_MIN_PY" >/dev/null 2>&1
}

_tortoise_script_interp() {
  local first rest cmd
  if [ -z "${1:-}" ] || [ ! -f "$1" ] || [ ! -r "$1" ]; then
    return 0
  fi
  first=""
  IFS= read -r first < "$1" 2>/dev/null || return 0
  case "$first" in
    '#!'*) : ;;
    *) return 0 ;;
  esac
  rest="${first#\#!}"
  rest="${rest#"${rest%%[![:space:]]*}"}"
  cmd="${rest%%[[:space:]]*}"
  case "$cmd" in
    */env | env)
      rest="${rest#"$cmd"}"
      rest="${rest#"${rest%%[![:space:]]*}"}"
      case "$rest" in
        -* | '') return 0 ;;
      esac
      cmd="${rest%%[[:space:]]*}"
      ;;
  esac
  case "$cmd" in
    *python*) printf '%s\n' "$cmd" ;;
  esac
  return 0
}

_tortoise_bin_qualifies() {
  local interp
  if [ -z "${1:-}" ] || [ ! -x "$1" ]; then
    return 1
  fi
  interp="$(_tortoise_script_interp "$1")"
  if [ -z "$interp" ]; then
    return 0
  fi
  case "$interp" in
    /*) : ;;
    *) interp="$(command -v "$interp" 2>/dev/null || true)" ;;
  esac
  _tortoise_py_qualifies "$interp"
}

_tortoise_dir_python() {
  local dir="${1:-}" probe depth
  if [ -n "${PYTHON_BIN:-}" ]; then
    printf '%s\n' "$PYTHON_BIN"
    return 0
  fi
  if [ -n "$dir" ] && _tortoise_py_qualifies "$dir/.venv/bin/python"; then
    printf '%s\n' "$dir/.venv/bin/python"
    return 0
  fi
  probe="$dir"
  depth=0
  while [ "$depth" -lt 5 ]; do
    if [ -z "$probe" ] || [ "$probe" = "/" ]; then
      break
    fi
    if [ -f "$probe/pyvenv.cfg" ]; then
      if _tortoise_py_qualifies "$probe/bin/python"; then
        printf '%s\n' "$probe/bin/python"
        return 0
      fi
      break
    fi
    probe="${probe%/*}"
    depth=$((depth + 1))
  done
  if [ -n "${VIRTUAL_ENV:-}" ] && _tortoise_py_qualifies "$VIRTUAL_ENV/bin/python"; then
    printf '%s\n' "$VIRTUAL_ENV/bin/python"
    return 0
  fi
  probe="$(command -v python3 2>/dev/null || true)"
  if _tortoise_py_qualifies "$probe"; then
    printf '%s\n' "$probe"
    return 0
  fi
  return 1
}

_tortoise_dir_runnable() {
  local dir="${1:-}" probe depth
  if [ -z "$dir" ]; then
    return 1
  fi
  if _tortoise_bin_qualifies "$dir/.venv/bin/tortoise"; then
    return 0
  fi
  probe="$dir"
  depth=0
  while [ "$depth" -lt 5 ]; do
    if [ -z "$probe" ] || [ "$probe" = "/" ]; then
      break
    fi
    if [ -f "$probe/pyvenv.cfg" ]; then
      if _tortoise_bin_qualifies "$probe/bin/tortoise"; then
        return 0
      fi
      break
    fi
    probe="${probe%/*}"
    depth=$((depth + 1))
  done
  _tortoise_dir_python "$dir" >/dev/null 2>&1
}

IN="$(cat)"
[ -z "$IN" ] && exit 0

PY3="${PYTHON_BIN:-$(command -v python3 || true)}"
[ -z "$PY3" ] && exit 0

# ── Extract query signal + apply per-session noise budget ─────────────────
# Prints 3 lines when eligible to query the reflex:
#   line 1: STATE_FILE path (for recording post-injection state)
#   line 2: SIGNAL_HASH
#   line 3: PAYLOAD_JSON ({window, session_id, min_confidence, max_pointers})
# Prints nothing and exits 0 when filtered, throttled, capped, or deduplicated.
PREP="$(printf '%s' "$IN" | "$PY3" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import hashlib, json, os, time
from pathlib import Path

raw = sys.stdin.read()
try:
    d = json.loads(raw)
except Exception:
    raise SystemExit(0)
if not isinstance(d, dict):
    raise SystemExit(0)

tool_name = str(d.get("tool_name") or "").strip()
tl = tool_name.lower()
# Never self-trigger on Tortoise MCP tools.
if tl.startswith("tortoise_") or "mcp_tortoise" in tl or "mcp__tortoise" in tl:
    raise SystemExit(0)

parts = []
if tool_name:
    parts.append(f"tool:{tool_name}")

tool_input = d.get("tool_input")
if isinstance(tool_input, dict):
    for key in ("file_path", "path", "target_file", "command", "query", "pattern", "symbol", "url"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(f"{key}:{val.strip()[:240]}")
elif isinstance(tool_input, str) and tool_input.strip():
    parts.append(tool_input.strip()[:240])

tool_output = d.get("tool_output")
if isinstance(tool_output, str) and tool_output.strip():
    parts.append(tool_output.strip()[:800])
elif isinstance(tool_output, dict):
    snippet = json.dumps(tool_output, ensure_ascii=False)[:800]
    if snippet.strip():
        parts.append(snippet.strip())

signal = " ".join(parts).replace("\r", " ").strip()
if len(signal) < 24:
    raise SystemExit(0)

sid_raw = d.get("session_id") or d.get("sessionId") or ""
sid = str(sid_raw).replace("\r", "").replace("\n", "").replace("\x00", "").strip()[:256]
state_key = sid or "default"

try:
    cooldown_s = float(os.environ.get("TORTOISE_CURSOR_POST_TOOL_COOLDOWN_S", "30"))
except ValueError:
    cooldown_s = 30.0
try:
    max_per_session = int(os.environ.get("TORTOISE_CURSOR_POST_TOOL_MAX_PER_SESSION", "3"))
except ValueError:
    max_per_session = 3
if max_per_session <= 0:
    raise SystemExit(0)

state_override = os.environ.get("TORTOISE_CURSOR_POST_TOOL_STATE_DIR", "").strip()
state_dir = Path(state_override) if state_override else (Path.home() / ".tortoise" / "cursor-post-tool")
state_dir.mkdir(parents=True, exist_ok=True)
try:
    os.chmod(state_dir, 0o700)
except OSError:
    pass
state_file = state_dir / (hashlib.sha256(state_key.encode("utf-8")).hexdigest()[:24] + ".json")

now = time.time()
st = {"count": 0, "last_injected_ts": 0.0, "seen_hashes": []}
if state_file.is_file():
    try:
        loaded = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            st["count"] = int(loaded.get("count") or 0)
            st["last_injected_ts"] = float(loaded.get("last_injected_ts") or 0.0)
            sh = loaded.get("seen_hashes")
            if isinstance(sh, list):
                st["seen_hashes"] = [str(x) for x in sh[-64:]]
    except Exception:
        pass

if st["count"] >= max_per_session:
    raise SystemExit(0)
if st["last_injected_ts"] > 0 and (now - st["last_injected_ts"]) < cooldown_s:
    raise SystemExit(0)

sig_hash = hashlib.sha256(signal.encode("utf-8")).hexdigest()[:16]
if sig_hash in st["seen_hashes"]:
    raise SystemExit(0)

# Record seen signal hash immediately (0600) so identical retries do not re-query.
st["seen_hashes"].append(sig_hash)
st["seen_hashes"] = st["seen_hashes"][-64:]
tmp_path = str(state_file) + f".tmp.{os.getpid()}"
fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    os.write(fd, (json.dumps(st) + "\n").encode("utf-8"))
finally:
    os.close(fd)
os.replace(tmp_path, state_file)

payload = {
    "window": [{"role": "user", "content": signal[:4000]}],
    "session_id": sid or None,
    "min_confidence": 0.80,
    "max_pointers": 2,
}
print(str(state_file))
print(sig_hash)
print(json.dumps(payload, ensure_ascii=False))
' 2>/dev/null || true)"

[ -z "$PREP" ] && exit 0
STATE_FILE="$(printf '%s\n' "$PREP" | sed -n '1p')"
PAYLOAD_JSON="$(printf '%s\n' "$PREP" | sed -n '3p')"
[ -z "$PAYLOAD_JSON" ] && exit 0

# ── Resolve reflex candidates (first successful candidate wins, #8106) ────
TORTOISE_MODULE=""
for CANDIDATE in "${TORTOISE_SRC_DIR:-}" \
                 "$(cat "${HOME:-/nonexistent}/.tortoise/hook-src-dir" 2>/dev/null || true)" \
                 "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." 2>/dev/null && pwd || true)"; do
  if [ -n "$CANDIDATE" ] && [ -d "$CANDIDATE/tortoise" ]; then
    if _tortoise_dir_runnable "$CANDIDATE"; then
      TORTOISE_MODULE="$CANDIDATE"
      break
    fi
  fi
done

TORTOISE_VENV=""
if [ -n "$TORTOISE_MODULE" ]; then
  _probe="$TORTOISE_MODULE"
  _depth=0
  while [ "$_depth" -lt 5 ]; do
    if [ -z "$_probe" ] || [ "$_probe" = "/" ]; then
      break
    fi
    if [ -f "$_probe/pyvenv.cfg" ]; then
      TORTOISE_VENV="$_probe"
      break
    fi
    _probe="${_probe%/*}"
    _depth=$((_depth + 1))
  done
fi

PATH_TORTOISE="$(command -v tortoise || true)"
if [ -n "$PATH_TORTOISE" ] && ! _tortoise_bin_qualifies "$PATH_TORTOISE"; then
  PATH_TORTOISE=""
fi

PYTHON_RUN="${PYTHON_BIN:-}"
if [ -z "$PYTHON_RUN" ] && [ -n "$TORTOISE_MODULE" ]; then
  PYTHON_RUN="$(_tortoise_dir_python "$TORTOISE_MODULE" || true)"
fi

VOL_ARGS=("volunteer" "--auto" "--harness" "cursor" "--json")
RAW_OUT=""
_ANSWERED=""

_try_vol() {
  local out
  if out="$(printf '%s' "$PAYLOAD_JSON" | "$@" 2>/dev/null)"; then
    printf '%s' "$out"
    return 0
  fi
  return 1
}

if [ -n "$PATH_TORTOISE" ]; then
  if RAW_OUT="$(_try_vol "$PATH_TORTOISE" "${VOL_ARGS[@]}")"; then
    _ANSWERED="PATH"
  fi
fi
if [ -z "$_ANSWERED" ] && [ -n "$TORTOISE_MODULE" ] \
   && _tortoise_bin_qualifies "$TORTOISE_MODULE/.venv/bin/tortoise"; then
  if RAW_OUT="$(_try_vol "$TORTOISE_MODULE/.venv/bin/tortoise" "${VOL_ARGS[@]}")"; then
    _ANSWERED="checkout-venv"
  fi
fi
if [ -z "$_ANSWERED" ] && [ -n "$TORTOISE_VENV" ] \
   && _tortoise_bin_qualifies "$TORTOISE_VENV/bin/tortoise"; then
  if RAW_OUT="$(_try_vol "$TORTOISE_VENV/bin/tortoise" "${VOL_ARGS[@]}")"; then
    _ANSWERED="owning-venv"
  fi
fi
if [ -z "$_ANSWERED" ] && [ -n "${VIRTUAL_ENV:-}" ] \
   && _tortoise_bin_qualifies "$VIRTUAL_ENV/bin/tortoise"; then
  if RAW_OUT="$(_try_vol "$VIRTUAL_ENV/bin/tortoise" "${VOL_ARGS[@]}")"; then
    _ANSWERED="active-venv"
  fi
fi
if [ -z "$_ANSWERED" ] && [ -n "$PYTHON_RUN" ] && [ -n "$TORTOISE_MODULE" ]; then
  if RAW_OUT="$(_try_vol "$PYTHON_RUN" -c 'import sys; sys.path[:] = [p for p in sys.path if p not in ("", ".")]; sys.path.insert(0, sys.argv[1]); from tortoise.__main__ import main; raise SystemExit(main(sys.argv[2:]))' "$TORTOISE_MODULE" "${VOL_ARGS[@]}")"; then
    _ANSWERED="module"
  fi
fi

[ -z "$_ANSWERED" ] && exit 0
[ -z "$(printf '%s' "$RAW_OUT" | tr -d '[:space:]')" ] && exit 0

# ── Parse --json block, update injection counter/timestamp, emit Cursor JSON ─
export TORTOISE_POST_TOOL_RAW="$RAW_OUT"
export TORTOISE_POST_TOOL_STATE_FILE="$STATE_FILE"
"$PY3" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json, os, time
from pathlib import Path

raw = os.environ.get("TORTOISE_POST_TOOL_RAW", "")
block = ""
try:
    parsed = json.loads(raw)
    if isinstance(parsed, dict):
        if parsed.get("policy_disabled") or parsed.get("status") == "error":
            raise SystemExit(0)
        b = parsed.get("block")
        if isinstance(b, str):
            block = b.strip()
except ValueError:
    block = raw.strip()

if not block:
    raise SystemExit(0)

# Charge the session cap & cooldown only when a non-empty block is actually emitted.
sf = os.environ.get("TORTOISE_POST_TOOL_STATE_FILE", "")
if sf:
    try:
        p = Path(sf)
        st = {"count": 0, "last_injected_ts": 0.0, "seen_hashes": []}
        if p.is_file():
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                st.update(loaded)
        st["count"] = int(st.get("count") or 0) + 1
        st["last_injected_ts"] = time.time()
        tmp_path = str(p) + f".tmp.{os.getpid()}"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (json.dumps(st) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp_path, p)
    except Exception:
        pass

print(json.dumps({"additional_context": block}))
' 2>/dev/null || true

exit 0
