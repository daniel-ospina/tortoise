#!/usr/bin/env bash
# tortoise-hook-version: 5
# Tortoise per-turn volunteering-memory injection for Google Antigravity — PreInvocation hook (#15820).
#
# Live-verified Antigravity PreInvocation contract (agy-customizations/docs/hooks.md):
#   - Fires before every model call; `invocationNum == 0` marks the start of a user turn.
#   - Strictly gated on `invocationNum == 0` so mid-turn tool loops incur zero graph calls.
#   - Skips child subagents (`conversationId != rootConversationId`).
#   - Stdout is strict protojson `PreInvocationHookResult`:
#       {"injectSteps": [{"systemMessage": {"systemMessage": "<block>"}}]}
#     or `{"injectSteps": []}` on skip / disable / empty / error.
#   - When visibility == "marker", attaches `metadata.user_markdown` so the UI
#     renders a compact inline disclosure without sending extra prose to the model.
set -uo pipefail

# 0ms kill-switch fast-path (#15816)
case "${TORTOISE_INJECT:-}" in
  0|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]|[Oo][Ff][Ff]) printf '{"injectSteps": []}\n'; exit 0 ;;
esac
case "${TORTOISE_VOLUNTEER_DISABLE:-}" in
  1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn]) printf '{"injectSteps": []}\n'; exit 0 ;;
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

_record_breadcrumb() {
  local harness="$1" detail="$2" kind="${3:-install-inert}"
  local receipt_dir crumb_dir stamp esc esc_harness crumb_file
  receipt_dir="${TORTOISE_IMPORT_RECEIPT_DIR:-${HOME:-/nonexistent}/.tortoise/import-receipts}"
  while [ "${receipt_dir%/}" != "$receipt_dir" ] && [ "$receipt_dir" != "/" ]; do
    receipt_dir="${receipt_dir%/}"
  done
  case "$receipt_dir" in
    */*) crumb_dir="${receipt_dir%/*}/capture-errors" ;;
    *) crumb_dir="capture-errors" ;;
  esac
  stamp="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
  esc="$(_tortoise_json_escape "$detail")"
  esc_harness="$(_tortoise_json_escape "$harness")"
  mkdir -p "$crumb_dir" 2>/dev/null || true
  case "$kind" in
    capture-failure) crumb_file="$harness.json" ;;
    install-inert) crumb_file="$harness-install.json" ;;
    *) return 0 ;;
  esac
  {
    printf '{\n  "harness": "%s",\n  "detail": "%s",\n  "recorded_at": "%s",\n  "kind": "%s"\n}\n' \
      "$esc_harness" "$esc" "$stamp" "$kind" \
      > "$crumb_dir/$crumb_file"
  } 2>/dev/null || true
}

RAW_STDIN="$(cat 2>/dev/null || true)"
if [ -z "$(printf '%s' "$RAW_STDIN" | tr -d '[:space:]')" ]; then
  printf '{"injectSteps": []}\n'
  exit 0
fi

# Resolve tortoise binary / module dir / Python interpreter once.
TORTOISE_BIN="$(command -v tortoise || true)"
if [ -n "$TORTOISE_BIN" ] && ! _tortoise_bin_qualifies "$TORTOISE_BIN"; then
  TORTOISE_BIN=""
fi
TORTOISE_MODULE=""
for CANDIDATE in "${TORTOISE_SRC_DIR:-}" \
                 "$(cat "${HOME:-/nonexistent}/.tortoise/hook-src-dir" 2>/dev/null || true)" \
                 "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." 2>/dev/null && pwd || true)"; do
  if [ -n "$CANDIDATE" ] && [ -d "$CANDIDATE/tortoise" ] && _tortoise_dir_runnable "$CANDIDATE"; then
    TORTOISE_MODULE="$CANDIDATE"
    break
  fi
done
if [ -z "$TORTOISE_BIN" ] && [ -n "$TORTOISE_MODULE" ] \
   && _tortoise_bin_qualifies "$TORTOISE_MODULE/.venv/bin/tortoise"; then
  TORTOISE_BIN="$TORTOISE_MODULE/.venv/bin/tortoise"
fi
PYTHON_BIN="${PYTHON_BIN:-$(_tortoise_dir_python "${TORTOISE_MODULE:-}" || true)}"
PY_PARSE="${PYTHON_BIN:-$(command -v python3 2>/dev/null || true)}"
if [ -z "$PY_PARSE" ] || { [ -z "$TORTOISE_BIN" ] && [ -z "$TORTOISE_MODULE" ]; }; then
  _record_breadcrumb antigravity \
    "the installed Antigravity PreInvocation hook could not resolve a tortoise module dir or binary, so no memory was injected"
  printf '{"injectSteps": []}\n'
  exit 0
fi

# Parse PreInvocation payload: gate on invocationNum == 0, skip child subagents,
# extract lastUserInput + conversationId + cwd.
export TORTOISE_AGY_STDIN="$RAW_STDIN"
PARSED="$("$PY_PARSE" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json, os, re
raw = os.environ.get("TORTOISE_AGY_STDIN", "")
try:
    d = json.loads(raw)
except Exception:
    raise SystemExit(0)
if not isinstance(d, dict):
    raise SystemExit(0)
try:
    inv = int(d.get("invocationNum") or 0)
except (TypeError, ValueError):
    inv = 0
if inv != 0:
    raise SystemExit(0)
cid = str(d.get("conversationId") or "").strip()
rid = str(d.get("rootConversationId") or "").strip()
if cid and rid and cid != rid:
    raise SystemExit(0)
prompt = str(d.get("lastUserInput") or "")
# This standalone hook can run without the package on the parser path.
# Match session_import.parsers: strip scaffold outside a request body, and
# keep user-typed scaffold markup inside the request.
SCAFFOLD = re.compile(
    r"<\s*(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|t3_code_instructions)\s*>.*?</\s*\1\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)
REQUEST = re.compile(
    r"<\s*USER_REQUEST\s*>\s*(.*?)\s*</\s*USER_REQUEST\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)
blocks = list(SCAFFOLD.finditer(prompt))
if blocks:
    reqs = [m for m in REQUEST.finditer(prompt)
            if not any(b.start() <= m.start() and m.end() <= b.end()
                       for b in blocks)]
    out, pos = [], 0
    for b in blocks:
        if any(r.start() <= b.start() and b.end() <= r.end() for r in reqs):
            continue
        out.append(prompt[pos:b.start()])
        pos = b.end()
    out.append(prompt[pos:])
    prompt = "".join(out)
bodies = REQUEST.findall(prompt)
if bodies:
    prompt = "\n\n".join(b.strip() for b in bodies if b.strip())
prompt = prompt.strip()
# One user turn must fit the volunteer window including its 64-byte overhead.
prompt = prompt.encode("utf-8")[:15 * 1024 - 64].decode("utf-8", "ignore").strip()
if not prompt:
    raise SystemExit(0)
cwd = str(d.get("cwd") or "").strip()
if not cwd:
    ws = d.get("workspacePaths")
    if isinstance(ws, list) and ws and isinstance(ws[0], str):
        cwd = ws[0].strip()
print(json.dumps({"session_id": cid, "cwd": cwd, "window": [{"role": "user", "content": prompt}]}))
' 2>/dev/null || true)"

if [ -z "$PARSED" ]; then
  printf '{"injectSteps": []}\n'
  exit 0
fi

export TORTOISE_AGY_PARSED="$PARSED"
META="$("$PY_PARSE" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json, os
d = json.loads(os.environ.get("TORTOISE_AGY_PARSED", "{}"))
print(d.get("session_id", "") + "\t" + d.get("cwd", ""))
' 2>/dev/null || true)"
IFS=$'\t' read -r _SID _CWD <<< "$META"

VOL_ARGS=(volunteer --auto --harness antigravity --json)
if [ -n "$_SID" ]; then
  VOL_ARGS+=(--session-id "$_SID")
fi
if [ -n "$_CWD" ] && [ -d "$_CWD" ]; then
  VOL_ARGS+=(--dir "$_CWD")
fi

WINDOW_JSON="$("$PY_PARSE" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json, os
d = json.loads(os.environ.get("TORTOISE_AGY_PARSED", "{}"))
print(json.dumps(d.get("window") or []))
' 2>/dev/null || true)"

RAW_OUT=""
if [ -n "$TORTOISE_BIN" ]; then
  RAW_OUT="$(printf '%s' "$WINDOW_JSON" | "$TORTOISE_BIN" "${VOL_ARGS[@]}" 2>/dev/null || true)"
elif [ -n "$PYTHON_BIN" ] && [ -d "${TORTOISE_MODULE:-}/tortoise" ]; then
  RAW_OUT="$(printf '%s' "$WINDOW_JSON" | "$PYTHON_BIN" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
sys.path.insert(0, sys.argv[1])
from tortoise.__main__ import main
raise SystemExit(main(sys.argv[2:]))
' "$TORTOISE_MODULE" "${VOL_ARGS[@]}" 2>/dev/null || true)"
fi

if [ -z "$(printf '%s' "$RAW_OUT" | tr -d '[:space:]')" ]; then
  printf '{"injectSteps": []}\n'
  exit 0
fi

export TORTOISE_VOLUNTEER_RAW="$RAW_OUT"
"$PY_PARSE" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json, os
raw = os.environ.get("TORTOISE_VOLUNTEER_RAW", "")
block = ""
vis = "silent"
ptr_count = 0
try:
    parsed = json.loads(raw)
    if isinstance(parsed, dict):
        if parsed.get("policy_disabled") or parsed.get("status") == "error":
            print(json.dumps({"injectSteps": []}))
            raise SystemExit(0)
        deg = parsed.get("degraded_reason")
        if isinstance(deg, str) and deg.strip():
            sys.stderr.write("tortoise: volunteer degraded: " + deg.strip() + "\n")
        block = parsed.get("block") or ""
        vis = parsed.get("visibility") or "silent"
        ptrs = parsed.get("pointers")
        if isinstance(ptrs, list):
            ptr_count = len(ptrs)
except ValueError:
    block = raw
if not isinstance(block, str) or not block.strip():
    print(json.dumps({"injectSteps": []}))
    raise SystemExit(0)
msg = {"systemMessage": block.strip()}
if vis == "marker":
    label = "1 memory" if ptr_count == 1 else (str(ptr_count) + " memories" if ptr_count > 0 else "memory")
    msg["metadata"] = {"user_markdown": "*Tortoise recalled " + label + "*"}
print(json.dumps({"injectSteps": [{"systemMessage": msg}]}))
' 2>/dev/null || printf '{"injectSteps": []}\n'
exit 0
