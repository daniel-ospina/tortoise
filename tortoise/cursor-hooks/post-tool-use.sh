#!/usr/bin/env bash
# tortoise-hook-version: 15
# Tortoise mid-turn memory injection for Cursor — postToolUse hook (#8109).
#
# Verified against cursor.com/docs/agent/hooks:
#   - Input (stdin JSON): {conversation_id, transcript_path, cwd, hook_event_name,
#     tool_name, tool_input, tool_output} (session_id/sessionId accepted too)
#   - Output (stdout JSON): {"additional_context": "<text>"} (EXACT single
#     snake_case key; Cursor's validator rejects unknown sibling keys)
#
# Noise-budget controls (answering #8109's open questions):
#   1. Self-referential tool filter: skips `tortoise_*` / `mcp_tortoise_*` /
#      `MCP:tortoise_*` tools.
#   2. Minimum signal gate: skips empty/trivial tool inputs/outputs (<24 chars of
#      extracted content, not a long tool-name alone).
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

# BEGIN tortoise-interp-guard (#4848)
#
# A capture seam must never hand the `tortoise` package to an interpreter that
# cannot import it. `python3` on a stock macOS box is 3.9 while the package
# needs 3.12+ (`datetime.UTC`, `tortoise/quota.py`), so a source tree holding
# `tortoise/` but no `.venv` used to be ACCEPTED on that test alone and then
# run under the ambient interpreter — dying with
# `ImportError: cannot import name 'UTC' from 'datetime'`, an error that names
# nothing near the missing venv, at rc 0, so the only trace was a breadcrumb
# nobody read. EXISTENCE IS NOT USABILITY (#4848): every candidate this seam is
# about to EXECUTE is probed first, and an unusable one is SKIPPED so the
# resolution loop can still reach a later, runnable candidate.
#
# The floor travels as ARGV to the probe, so the check and the refusal text
# cannot disagree and one edit moves both. `PYTHON_BIN` in the ENVIRONMENT is an
# explicit operator override and is honoured as-is — never probed, never
# second-guessed.
_TORTOISE_MIN_PY="3.12"

# 0 when "$1" is an interpreter that can run this package, 1 otherwise.
# An unanswerable probe (missing, not executable, a python 2, a shell script
# wearing the name `python3`) is a REFUSAL: for an interpreter the seam is about
# to execute, "cannot tell" is not "yes".
_tortoise_py_qualifies() {
  if [ -z "${1:-}" ] || [ ! -x "$1" ]; then
    return 1
  fi
  "$1" -c 'import sys
raise SystemExit(0 if sys.version_info >= tuple(int(p) for p in sys.argv[1].split(".")) else 1)' \
    "$_TORTOISE_MIN_PY" >/dev/null 2>&1
}

# The interpreter a console script names on its `#!` line, or nothing when the
# script is not python at all. A console script is only as usable as that
# interpreter: a stale venv's `bin/tortoise` still names one that no longer
# exists, and accepting it runs into `bad interpreter` — the same silent
# no-capture, one layer down. UNKNOWN (a `#!/bin/sh` wrapper, an unreadable
# file) is NOT a refusal: this guard only judges what it can see.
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
      # `#!/usr/bin/env python3` names an interpreter to LOOK UP, not to test.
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

# 0 when the console script "$1" would run under a qualifying interpreter.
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

# The interpreter this seam WOULD use for the module dir "$1", by the same
# precedence the seams resolve in. Prints nothing when there is none at all.
# DIAGNOSIS only — never a gate.
_tortoise_candidate_python() {
  local dir="${1:-}"
  if [ -n "${PYTHON_BIN:-}" ]; then
    printf '%s\n' "$PYTHON_BIN"
  elif [ -n "$dir" ] && [ -x "$dir/.venv/bin/python" ]; then
    printf '%s\n' "$dir/.venv/bin/python"
  elif [ -n "${VIRTUAL_ENV:-}" ] && [ -x "$VIRTUAL_ENV/bin/python" ]; then
    printf '%s\n' "$VIRTUAL_ENV/bin/python"
  else
    command -v python3 2>/dev/null || true
  fi
}

# The interpreter this seam would RUN the module dir "$1" with, or nothing when
# there is none. THIS is the precedence: `_tortoise_dir_runnable` accepts a
# candidate exactly when something can run it, and the seam's own resolution
# takes its interpreter from HERE — so ACCEPTANCE and EXECUTION cannot disagree.
# They did (#4848 review): the predicate blessed a wheel tree through the
# `pyvenv.cfg` walk-up and an active `$VIRTUAL_ENV` while the resolution
# ladders knew neither, so a candidate the guard had just called RUNNABLE was
# then refused as un-runnable — or, in the codex/cursor seams, crashed at an
# unset `PYTHON_BIN` BEFORE the refusal could record its breadcrumb. One
# predicate, one answer.
_tortoise_dir_python() {
  local dir="${1:-}" probe depth found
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
  found="$(command -v python3 2>/dev/null || true)"
  if _tortoise_py_qualifies "$found"; then
    printf '%s\n' "$found"
    return 0
  fi
  return 1
}

# 0 when this seam can actually RUN the checkout at "$1". Holding `tortoise/`
# is not that (#4848): the tree must offer an entry point this guard accepts. A
# WHEEL install resolves a module dir INSIDE a venv's site-packages, where there
# is no `.venv` beneath it — the venv that OWNS the tree is the one marked by
# `pyvenv.cfg`, found by walking up (bounded), the same way the seams' own wheel
# probe does (#2385). The console-script legs stay here because a seam that
# resolves `TORTOISE_BIN` runs the SCRIPT, not an interpreter; every interpreter
# leg lives in `_tortoise_dir_python` alone, so acceptance and execution share
# one answer instead of two that can drift (#4848 review).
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

# JSON-escape "$1" for a breadcrumb `detail`/`harness` field. A capture error is
# arbitrary server text and DOES contain double quotes (the 504 body is
# `{"detail":"…"}`), and #4848 splices FILESYSTEM PATHS into the same field — a
# backslash (legal on macOS/Linux) or a quote turns the record into invalid
# JSON. That is not cosmetic: `session verify` cannot tell an unparseable
# breadcrumb from NO breadcrumb (`session_verify.py` returns None on ValueError),
# so an inert install would report as PROVEN — the #4314 inversion this file
# exists to prevent. Order matters: backslash FIRST, then the quote, then the
# control characters (each insertion adds its own backslash, so escaping the
# backslash last would double-escape it). The C0 set matters for more than
# cosmetics: `sessions import` ALREADY writes this same file with `json.dumps`
# on its own failure branches, so an unescaped tab or CR here would REPLACE a
# valid breadcrumb with an unparseable one and destroy the evidence this change
# exists to preserve (#4714). BS and FF use their JSON escapes rather than being
# dropped, and those two ARE lossless. The remaining C0 bytes (0x01-0x07, VT,
# 0x0E-0x1F) have NO JSON escape and are DELIBERATELY DISCARDED by the sweep
# below: a per-byte `\u00XX` rewrite is not expressible in pure shell (this
# function is also the evidence path reached BECAUSE python3 is missing), and a
# raw ESC or VT inside a path is a hostile-byte signal, not something a user
# reads. The consequence is named here so it is not mistaken for losslessness:
# a path carrying one of those bytes is recorded with that byte REMOVED, so the
# remedy text can name a slightly different path. Everything else round-trips
# exactly and the record is always parseable — which is what makes it evidence.
# PURE SHELL: this must run where python3 does not exist.
_tortoise_json_escape() {
  local esc="${1:-}"
  esc="${esc//\\/\\\\}"
  esc="${esc//\"/\\\"}"
  esc="${esc//$'\n'/\\n}"
  esc="${esc//$'\r'/\\r}"
  esc="${esc//$'\t'/\\t}"
  esc="${esc//$'\b'/\\b}"
  esc="${esc//$'\f'/\\f}"
  esc="$(printf '%s' "$esc" | tr -d '\000-\010\013\014\016-\037')"
  printf '%s' "$esc"
  return 0
}

# The clause a refusal splices in when a candidate was found but could not be
# run. Names the interpreter AND its version, because the whole defect is a
# message that pointed at `datetime` instead of at "wrong interpreter".
_tortoise_unusable_reason() {
  local dir="${1:-}" probe version
  probe="$(_tortoise_candidate_python "$dir")"
  if [ -z "$probe" ]; then
    printf 'found no python3 interpreter'
    return 0
  fi
  version="$("$probe" -c 'import platform
print(platform.python_version())' 2>/dev/null || true)"
  if [ -z "$version" ]; then
    version="an unrecognised version"
  fi
  printf 'the interpreter available is %s at %s and cannot run it (tortoise needs Python %s+)' \
    "$version" "$probe" "$_TORTOISE_MIN_PY"
}
# END tortoise-interp-guard (#4848)

# ── The local capture-error breadcrumb ───────────────────────────────────
# #4314: a hook that injects nothing must leave EVIDENCE, never silence.
# Best-effort: a breadcrumb write can never break the exit-0 contract.
_record_breadcrumb() {
  # PURE SHELL, no python3: this is also the evidence path for the "resolved a
  # module dir but found no interpreter" branch, which is reached BECAUSE
  # python3 is missing — a python3-written breadcrumb could never run there.
  # The ``install-inert`` kind marks this as the INSTALL leg's own evidence and
  # keeps it distinguishable from a ``sessions import`` capture failure (#4314).
  # #5838: the two kinds occupy SEPARATE slots, so this writer never touches
  # the ``capture-failure`` file and cannot destroy a live quota/network
  # refusal. Best-effort: a breadcrumb write can never break the exit-0
  # contract.
  local harness="$1" detail="$2"
  local receipt_dir crumb_dir stamp
  # #4848: the refusal now splices a FILESYSTEM PATH into `detail`, so an
  # unescaped backslash or quote would make the record unparseable — and an
  # unparseable breadcrumb reads as NO breadcrumb, i.e. as a healthy install.
  # One escaper, shared by every seam (it lives in the guard block above).
  harness="$(_tortoise_json_escape "$harness")"
  detail="$(_tortoise_json_escape "$detail")"
  receipt_dir="${TORTOISE_IMPORT_RECEIPT_DIR:-${HOME:-/nonexistent}/.tortoise/import-receipts}"
  # Normalize to pathlib's `.parent` semantics (#4373 review). Python's
  # `Path(x).parent` DROPS trailing slashes before taking the parent; `${x%/*}`
  # does not — so `…/import-receipts/` made the shell write
  # `…/import-receipts/capture-errors/` while `session verify` read
  # `…/capture-errors/`, leaving the breadcrumb invisible and an INERT install
  # reading PROVEN. That is the exact false-PROVEN this seam exists to remove.
  while [ "${receipt_dir%/}" != "$receipt_dir" ] && [ "$receipt_dir" != "/" ]; do
    receipt_dir="${receipt_dir%/}"
  done
  case "$receipt_dir" in
    */*) crumb_dir="${receipt_dir%/*}/capture-errors" ;;
    *) crumb_dir="capture-errors" ;;
  esac
  stamp="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
  mkdir -p "$crumb_dir" 2>/dev/null || true
  # #5919: redirect the WHOLE write block. Bash opens redirections left to
  # right and reports a failed open of the STDOUT target BEFORE a trailing
  # `2>/dev/null` takes effect, so an unwritable target dir leaked the shell's
  # own error onto the hook's stderr. A block's stderr is established first.
  {
    printf '{\n  "harness": "%s",\n  "detail": "%s",\n  "recorded_at": "%s",\n  "kind": "install-inert"\n}\n' \
      "$harness" "$detail" "$stamp" \
      > "$crumb_dir/$harness-install.json"
  } 2>/dev/null || true
}

IN="$(cat)"
[ -z "$IN" ] && exit 0

PY3="${PYTHON_BIN:-$(command -v python3 || true)}"
[ -z "$PY3" ] && exit 0

# ── Extract query signal + apply per-session noise budget ─────────────────
# Prints 4 lines when eligible to query the reflex:
#   line 1: STATE_FILE path (for recording post-injection state)
#   line 2: SIGNAL_HASH
#   line 3: PAYLOAD_JSON ({window, session_id, min_confidence, max_pointers})
#   line 4: project CWD (forwarded as `--dir` for repo-level settings)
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
# Never self-trigger on Tortoise MCP tools. Cursor names MCP tools
# `MCP:<tool_name>`, and local names may carry mcp_/mcp__ prefixes too.
_tl_norm = tl
for _pref in ("mcp__", "mcp:", "mcp_"):
    if _tl_norm.startswith(_pref):
        _tl_norm = _tl_norm[len(_pref):]
        break
if (_tl_norm.startswith("tortoise_") or _tl_norm == "tortoise"
        or "mcp_tortoise" in tl or "mcp__tortoise" in tl):
    raise SystemExit(0)

tool_parts = []
if tool_name:
    tool_parts.append(f"tool:{tool_name}")

content_parts = []
tool_input = d.get("tool_input")
if isinstance(tool_input, dict):
    for key in ("file_path", "path", "target_file", "command", "query", "pattern", "symbol", "url"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            content_parts.append(f"{key}:{val.strip()[:240]}")
elif isinstance(tool_input, str) and tool_input.strip():
    content_parts.append(tool_input.strip()[:240])

tool_output = d.get("tool_output")
if isinstance(tool_output, str) and tool_output.strip():
    content_parts.append(tool_output.strip()[:800])
elif isinstance(tool_output, dict):
    snippet = json.dumps(tool_output, ensure_ascii=False)[:800]
    if snippet.strip():
        content_parts.append(snippet.strip())

content_signal = " ".join(content_parts).replace("\r", " ").strip()
# Gate on the extracted input/output CONTENT, not a long tool-name alone.
if len(content_signal) < 24:
    raise SystemExit(0)
signal = (" ".join(tool_parts + content_parts)).replace("\r", " ").strip()

sid_raw = (d.get("session_id") or d.get("sessionId")
           or d.get("conversation_id") or d.get("conversationId") or "")
cwd_raw = d.get("cwd")
if not isinstance(cwd_raw, str) or not cwd_raw.strip():
    roots = d.get("workspace_roots")
    cwd_raw = roots[0] if isinstance(roots, list) and roots and isinstance(roots[0], str) else ""
cwd = str(cwd_raw).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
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
print(cwd)
' 2>/dev/null || true)"

[ -z "$PREP" ] && exit 0
STATE_FILE="$(printf '%s\n' "$PREP" | sed -n '1p')"
PAYLOAD_JSON="$(printf '%s\n' "$PREP" | sed -n '3p')"
CWD="$(printf '%s\n' "$PREP" | sed -n '4p')"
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
if [ -n "${CWD:-}" ] && [ -d "$CWD" ]; then
  VOL_ARGS+=(--dir "$CWD")
fi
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

if [ -z "$_ANSWERED" ]; then
  _record_breadcrumb cursor "no runnable tortoise reflex was found"
  exit 0
fi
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
