#!/usr/bin/env bash
# tortoise-hook-version: 6
# Tortoise session capture for Google Antigravity — Stop hook (#15607).
#
# The `tortoise-hook-version` marker above is the install-contract generation
# for this hook (see tortoise/hook_install.py): column-0, one per file, bumped
# on ANY behavioural edit. 1 is the first generation for the Antigravity seam.
#
# ⛔ WHAT IS DOCUMENTED AND WHAT IS NOT (read this before editing).
# Antigravity's lifecycle-hook reference (antigravity.google/docs/hooks, read
# 2026-12-08) documents the file location, the event names, the handler shape
# and the stdin payload. The seam's unknowns were resolved on a live macOS
# install (#16011 / #16022): OAuth completes against the hosted endpoint, and
# `transcript.jsonl` uses `type: "USER_INPUT"` / `"PLANNER_RESPONSE"` records,
# which `tortoise.session_import.parsers.parse_antigravity` reads first
# (#16012). What remains unobserved on a live run is the Stop hook's STDIN
# PAYLOAD, and this header names where each unknown would land:
#
#   1. TRANSCRIPT LOCATION/SCHEMA - RESOLVED (#16011 / #16012). The docs put
#      `transcriptPath` on every hook payload
#      (<app_data_dir>/brain/<conversationId>/.system_generated/logs/
#      transcript.jsonl), this hook READS IT FROM THE PAYLOAD rather than
#      guessing a path, and the record schema is now known and mapped. The
#      tolerant union of sibling shapes is kept as a fallback only.
#   2. OAUTH against our hosted endpoint - RESOLVED live (#16011 / #16022);
#      see tortoise/antigravity_config.py.
#   3. THE PAYLOAD. Documented (conversationId / transcriptPath / workspacePaths
#      / cwd / hookEventName, plus fullyIdle + terminationReason on Stop). This
#      hook reads `fullyIdle`, `transcriptPath` and `conversationId` — it does
#      NOT read `workspacePaths`/`cwd` — and it tolerates every one of them
#      being absent: an absent field must degrade to "file nothing, leave a
#      breadcrumb", never to a crash.
#   4. TOOL NAMESPACING. Tools from a directly-configured server are lazy-loaded
#      by default and reached through `call_mcp_tool`; a plugin's server is
#      namespaced. This seam writes the DIRECT config entry (no plugin), so the
#      prompt copy names the tool, not a client-specific spelling.
#
# ── THE EVENT ──────────────────────────────────────────────────────────────
# `Stop` fires when the execution loop terminates. Its stdout is PARSED AS JSON
# (the documented output is `{"decision": "continue"}` to keep the agent
# going; any other value allows the stop), so this script's stdout must be a
# JSON object and NOTHING ELSE. Diagnostics therefore go to the breadcrumb file
# (see `_record_breadcrumb`), never to stdout.
#
# `Stop` can fire MORE THAN ONCE per conversation (one per terminated execution
# loop). The documented `fullyIdle` flag says whether the agent is really
# finished, so the capture half only files when it is not `false`; a session
# filed twice is de-duplicated by the server-side idempotency key regardless.
#
# ── WHY THIS HOOK DETACHES ─────────────────────────────────────────────────
# A `Stop` handler that performs the capture POST synchronously holds the
# agent's execution loop for the POST's duration. The hook therefore does the
# minimum a synchronous handler may do — read stdin into a temp file and hand
# off — and `nohup ... &` + `disown` the real worker. The Cursor seam
# (#3819) documents the same split for the same reason.
#
# Install once:
#   tortoise install antigravity        # this hook + its hooks.json registration
#
# The hook ALWAYS exits 0: memory capture must never block or fail a session.

set -uo pipefail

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
# Mirrors `tortoise.__main__._record_capture_error` (same file layout, same
# `TORTOISE_IMPORT_RECEIPT_DIR` override) for the one case that helper cannot
# cover: the module dir did not resolve, so the Python helper is unreachable.
# A hook that captures nothing must leave EVIDENCE, never silence (#4314).
# Best-effort: a breadcrumb write can never break the exit-0 contract.
# The ONE derivation of a breadcrumb path in this script: `_record_breadcrumb`
# writes it and `_worker` snapshots it before invoking the CLI so the generic
# fallback never clobbers a richer record the CLI just wrote (#17757 review).
_breadcrumb_path_for() { # <harness> <kind> -> path on stdout (nothing for an unknown kind)
  local harness="$1" kind="${2:-install-inert}"
  local receipt_dir crumb_dir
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
  # #5838: `capture-failure` keeps the historical ``<harness>.json``;
  # `install-inert` takes ``<harness>-install.json``. Decided from the KIND,
  # which is the one input both the writer and `session verify` agree on.
  case "$kind" in
    capture-failure) printf '%s/%s.json\n' "$crumb_dir" "$harness" ;;
    install-inert) printf '%s/%s-install.json\n' "$crumb_dir" "$harness" ;;
    *) return 0 ;;
  esac
}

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
  # The ``kind`` argument distinguishes WHO is recording, and the distinction
  # is load-bearing: ``install-inert`` is the INSTALL leg's own evidence (an
  # installer that fired but captured nothing), while ``capture-failure`` is a
  # real capture failure. `session verify` READS the kind, so recording a
  # capture failure as ``install-inert`` would report a HEALTHY install as
  # INERT — precisely the inversion #4314 exists to prevent. It defaults to
  # the install-inert kind, so the pre-existing callers are unchanged.
  # #5838: the kind ALSO decides the SLOT (see below), and this is the ONE
  # place the filename is derived in this script.
  local harness="$1" detail="$2" kind="${3:-install-inert}"
  local crumb_path stamp
  crumb_path="$(_breadcrumb_path_for "$harness" "$kind")"
  # An unrecognised kind writes NOTHING.  The old `*)` arm fell back to the
  # capture slot — the one carrying a live quota/network refusal, i.e. exactly
  # the collision #5838 exists to remove — and it did so silently.
  [ -n "$crumb_path" ] || return 0
  stamp="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
  # JSON-escape the detail. A capture error is arbitrary server text and DOES
  # contain double quotes (the 504 body is ``{"detail":"…"}``), and #4848
  # splices FILESYSTEM PATHS in, where a backslash is legal — unescaped, either
  # one made the breadcrumb unparseable by `session verify` (measured #4714),
  # and an unparseable record reads as NO record, i.e. as a healthy install.
  # #4848 review: the escape itself now lives in ONE shared helper inside the
  # guard block (`_tortoise_json_escape`), so this seam and its siblings cannot
  # drift into "escaped here, raw a file over".
  local esc esc_harness esc_sid sid_field=""
  esc="$(_tortoise_json_escape "$detail")"
  esc_harness="$(_tortoise_json_escape "$harness")"
  # `_clear_breadcrumb_for` keeps an id-less capture-failure record (#4799), so a
  # shell-written one would sit stale forever once the session recovers. Carry
  # the conversation id when the payload supplied one so the record stays
  # identity-matchable.
  if [ "$kind" = "capture-failure" ] && [ -n "${CONVERSATION_ID:-}" ]; then
    esc_sid="$(_tortoise_json_escape "$CONVERSATION_ID")"
    sid_field=", \"session_id\": \"$esc_sid\""
  fi
  mkdir -p "${crumb_path%/*}" 2>/dev/null || true
  if [ "$kind" = "capture-failure" ]; then
    # The CLI owns the live slot. Publish a complete fallback only if the
    # slot is empty, even if another worker writes while this one is running.
    # Require a fresh transcript observation before an older drain can clear it.
    local pending
    case "$CAPTURE_OBSERVED_NS" in ""|*[!0-9]*) return 0 ;; esac
    pending="$(mktemp "${crumb_path%/*}/.antigravity-fallback.XXXXXX" 2>/dev/null)" || return 0
    {
      if printf '{\n  "harness": "%s",\n  "detail": "%s",\n  "recorded_at": "%s",\n  "kind": "%s",\n  "phase": "transcript",\n  "recorded_at_ns": %s%s\n}\n' \
        "$esc_harness" "$esc" "$stamp" "$kind" "$CAPTURE_OBSERVED_NS" "$sid_field" > "$pending"; then
        # Match the CLI lock and success watermark even when its package
        # cannot start. The hard link never replaces an existing record.
        "$PARSE_PY" -I -c '
import fcntl
import json
import os
import sys
from pathlib import Path

pending, target, session_id, observed_ns = sys.argv[1:]
target = Path(target)
try:
    fd = os.open(target.with_name(".antigravity.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            seen = json.loads(target.with_name(".antigravity.observed").read_text())
        except (OSError, ValueError):
            seen = {}
        last_ok = seen.get(session_id) if isinstance(seen, dict) else None
        if type(last_ok) is not int or last_ok <= int(observed_ns):
            os.link(pending, target)
except OSError:
    pass
' "$pending" "$crumb_path" "${CONVERSATION_ID:-}" "$CAPTURE_OBSERVED_NS" || true
      fi
      rm -f "$pending"
    } 2>/dev/null || true
    return 0
  fi
  # #5919: redirect the WHOLE write block. Bash opens redirections left to
  # right and reports a failed open of the STDOUT target BEFORE a trailing
  # `2>/dev/null` takes effect, so an unwritable target dir leaked the shell's
  # own error onto the worker's stderr. A block's stderr is established first.
  {
    printf '{\n  "harness": "%s",\n  "detail": "%s",\n  "recorded_at": "%s",\n  "kind": "%s"%s\n}\n' \
      "$esc_harness" "$esc" "$stamp" "$kind" "$sid_field" \
      > "$crumb_path"
  } 2>/dev/null || true
}


# ── The payload fields this seam reads ───────────────────────────────────
# Names come from the documented common payload (camelCase). Parse them with
# `python3` ONLY (the guard above has already resolved a usable one on the
# capture path); pure shell has no JSON reader and a regex over JSON is the
# class of defect that mangles an escaped quote into a wrong transcript path.
_worker() {
  PAYLOAD="${TORTOISE_ANTIGRAVITY_PAYLOAD:-}"
  [ -n "$PAYLOAD" ] && [ -f "$PAYLOAD" ] || exit 0

  # ⛔ THE PARSE INTERPRETER IS RESOLVED, NOT ASSUMED. A GUI-launched client
  # starts with no shell profile, so `python3` may be absent from PATH entirely.
  # The parse below used to be spelled `python3 -c`, which yielded NOTHING
  # there; the worker then fell through to the `IDLE` test and exited 0 in
  # SILENCE — the one failure this file's breadcrumbs exist to prevent (#4314),
  # on the host class where capture would otherwise have worked.
  #
  # ORDER, and why: the operator's own knob first (`PYTHON_BIN` is "honoured
  # as-is — never probed, never second-guessed" per the guard block), then the
  # ambient interpreter, then `$VIRTUAL_ENV`, then a resolved checkout. The
  # parse needs nothing but stdlib `json`, so a bare interpreter is ENOUGH —
  # the checkout ladder is the last resort, not a gate on the first two.
  PARSE_PY="${PYTHON_BIN:-}"
  if [ -z "$PARSE_PY" ]; then
    PARSE_PY="$(command -v python3 || true)"
  fi
  if [ -z "$PARSE_PY" ] && [ -n "${VIRTUAL_ENV:-}" ]; then
    PARSE_PY="$(_tortoise_dir_python "$VIRTUAL_ENV" || true)"
  fi
  if [ -z "$PARSE_PY" ]; then
    for CANDIDATE in "${TORTOISE_SRC_DIR:-}" \
                     "$(cat "${HOME:-/nonexistent}/.tortoise/hook-src-dir" 2>/dev/null || true)" \
                     "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." 2>/dev/null && pwd || true)"; do
      if [ -n "$CANDIDATE" ] && [ -d "$CANDIDATE/tortoise" ]; then
        PARSE_PY="$(_tortoise_dir_python "$CANDIDATE" || true)"
        [ -n "$PARSE_PY" ] && break
      fi
    done
  fi
  if [ -z "$PARSE_PY" ]; then
    # The payload temp file holds the whole hook payload (including the last
    # user input): it is removed on EVERY exit from this point on, not only on
    # the ones that reached the parse.
    rm -f "$PAYLOAD" 2>/dev/null || true
    # ⛔ THE REMEDY MUST BE HONEST ABOUT WHICH LEGS HAVE A FLOOR. `PYTHON_BIN`
    # (here, and again inside `_tortoise_dir_python`) and `command -v python3`
    # are USED AS FOUND — never probed. The `$VIRTUAL_ENV` and checkout legs DO
    # go through `_tortoise_py_qualifies`, which refuses anything below 3.12 —
    # the package's floor, not something reading a JSON payload needs — so a
    # 3.10/3.11 venv or checkout is REJECTED here, and "provide a working .venv"
    # without naming the version would send the operator to a remedy that
    # cannot work.
    _record_breadcrumb antigravity \
      "the installed Antigravity Stop hook found no usable python3 on PATH and no Python 3.12+ interpreter from VIRTUAL_ENV, TORTOISE_SRC_DIR, \$HOME/.tortoise/hook-src-dir or ../.. (those legs require 3.12+, the version the package runs on; PYTHON_BIN and a PATH python3 are used as found), so it could not read the payload and captured nothing. Remedy: put a 3.12+ python3 on PATH, set PYTHON_BIN to one, or point VIRTUAL_ENV/TORTOISE_SRC_DIR at a 3.12+ environment"
    exit 0
  fi

  META="$("$PARSE_PY" -c '
import sys
# CWE-427: drop the process cwd before importing `json` — `python -c` puts cwd
# at sys.path[0], so a planted ./json.py in the workspace would execute here.
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json

try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
if not isinstance(d, dict):
    sys.exit(0)
def s(v):
    return v if isinstance(v, str) else ""
# `fullyIdle` is documented as REQUIRED on Stop. A payload that omits it is
# treated as idle (an older/other client shape) rather than as "not finished":
# refusing to file on an absent field would silently capture nothing for every
# session on that client, which is the failure mode a hook must never have.
print("0" if d.get("fullyIdle") is False else "1")
print(s(d.get("transcriptPath")))
print(s(d.get("conversationId")))
' < "$PAYLOAD" 2>/dev/null || true)"
  rm -f "$PAYLOAD" 2>/dev/null || true

  IDLE="$(printf '%s\n' "$META" | sed -n '1p')"
  TRANSCRIPT_PATH="$(printf '%s\n' "$META" | sed -n '2p')"
  CONVERSATION_ID="$(printf '%s\n' "$META" | sed -n '3p')"

  # ⛔ A PAYLOAD WE COULD NOT READ AT ALL IS ITS OWN STATE, AND IT MUST LEAVE
  # EVIDENCE. `IDLE` empty means the parse produced NOTHING — `$PARSE_PY`
  # produced none of its three lines (missing, not executable, or
  # present-and-executable but not a working python: the "shell script wearing
  # the name `python3`" shape the guard block names), or the payload was not a
  # JSON object. The ladder above already exits when NO interpreter resolves,
  # so this is the parse-failed state. ⛔ WITHOUT THIS BRANCH both cases fall
  # through the idle gate below (`"" != "1"`) into the "not finished" path and
  # exit 0 in SILENCE — which is exactly the state this file's header promises
  # never happens (#4314). It matters more here than anywhere else: the `Stop`
  # payload is UNVERIFIED (#15607 unknown 3), so a shape surprise is the
  # plausible failure. `_record_breadcrumb` is pure shell, so the evidence
  # still gets written when the interpreter is what is broken.
  if [ -z "$IDLE" ]; then
    _record_breadcrumb antigravity \
      "the installed Antigravity Stop hook could not read its stdin payload: $PARSE_PY produced no fields (it may be missing, not executable, or not a working python — a stub wearing the name), or the payload is not a JSON object, so nothing was filed. The Stop payload is unverified (#15607 unknown 3), so this is the shape to report, not to work around; if PYTHON_BIN is set, check that it runs a real python"
    exit 0
  fi

  # Not the real end of the conversation — a later Stop will file it.
  [ "$IDLE" = "1" ] || exit 0

  # No transcript path, nothing to file. The docs say the path is always
  # present; an absent one is a payload departure (unknown #3 above), and a
  # receipt is not a session.
  if [ -z "$TRANSCRIPT_PATH" ] || [ ! -f "$TRANSCRIPT_PATH" ]; then
    _record_breadcrumb antigravity \
      "the installed Antigravity Stop hook ran but the payload carried no readable transcriptPath (got ${TRANSCRIPT_PATH:-<absent>}), so nothing was filed — the payload's transcriptPath field is the leg still unobserved on a live run (#15607 unknown 3)"
    exit 0
  fi

  # ── Resolve the capture entry (PATH install -> .venv -> module) ────────
  # Same ladder as every other shell seam (#4314/#4848): the installer's
  # `hook-src-dir` record exists because `../..` from an installed hook is
  # `$HOME`, not a checkout.
  TORTOISE_MODULE=""
  TORTOISE_UNUSABLE_DIR=""
  for CANDIDATE in "${TORTOISE_SRC_DIR:-}" \
                   "$(cat "${HOME:-/nonexistent}/.tortoise/hook-src-dir" 2>/dev/null || true)" \
                   "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." 2>/dev/null && pwd || true)"; do
    if [ -n "$CANDIDATE" ] && [ -d "$CANDIDATE/tortoise" ]; then
      if _tortoise_dir_runnable "$CANDIDATE"; then
        TORTOISE_MODULE="$CANDIDATE"
        break
      fi
      [ -n "$TORTOISE_UNUSABLE_DIR" ] || TORTOISE_UNUSABLE_DIR="$CANDIDATE"
    fi
  done

  TORTOISE_BIN="$(command -v tortoise || true)"
  TORTOISE_UNUSABLE_BIN=""
  if [ -n "$TORTOISE_BIN" ] && ! _tortoise_bin_qualifies "$TORTOISE_BIN"; then
    TORTOISE_UNUSABLE_BIN="$TORTOISE_BIN"
    TORTOISE_BIN=""
  fi
  if [ -z "$TORTOISE_BIN" ] && [ -n "$TORTOISE_MODULE" ] \
     && _tortoise_bin_qualifies "$TORTOISE_MODULE/.venv/bin/tortoise"; then
    TORTOISE_BIN="$TORTOISE_MODULE/.venv/bin/tortoise"
  fi
  if [ -z "$TORTOISE_BIN" ] && [ -n "${VIRTUAL_ENV:-}" ] \
     && _tortoise_bin_qualifies "$VIRTUAL_ENV/bin/tortoise"; then
    TORTOISE_BIN="$VIRTUAL_ENV/bin/tortoise"
  fi
  if [ -z "$TORTOISE_BIN" ] && [ -z "$TORTOISE_MODULE" ]; then
    if [ -n "$TORTOISE_UNUSABLE_DIR" ]; then
      _record_breadcrumb antigravity \
        "the installed Antigravity Stop hook resolved a tortoise source dir at $TORTOISE_UNUSABLE_DIR but $(_tortoise_unusable_reason "$TORTOISE_UNUSABLE_DIR") and captured nothing. Remedy: create that checkout's venv (uv sync) or set TORTOISE_SRC_DIR to a checkout with a working .venv"
      exit 0
    fi
    if [ -n "$TORTOISE_UNUSABLE_BIN" ]; then
      _record_breadcrumb antigravity \
        "the installed Antigravity Stop hook found a tortoise binary at $TORTOISE_UNUSABLE_BIN but the interpreter on its #! line cannot run it (tortoise needs Python $_TORTOISE_MIN_PY+), and captured nothing. Remedy: reinstall it (uv tool install --force .) or set TORTOISE_SRC_DIR to a checkout with a working .venv"
      exit 0
    fi
    _record_breadcrumb antigravity \
      "the installed Antigravity Stop hook could not resolve a tortoise module dir (checked TORTOISE_SRC_DIR, \$HOME/.tortoise/hook-src-dir, and ../..), found no tortoise binary, and captured nothing"
    exit 0
  fi

  if [ -z "$TORTOISE_BIN" ]; then
    PYTHON_BIN="${PYTHON_BIN:-}"
    if [ -z "$PYTHON_BIN" ]; then
      PYTHON_BIN="$(_tortoise_dir_python "${TORTOISE_MODULE:-}" || true)"
    fi
    if [ -z "$PYTHON_BIN" ]; then
      _record_breadcrumb antigravity \
        "the installed Antigravity Stop hook resolved a tortoise module dir at ${TORTOISE_MODULE:-?} but $(_tortoise_unusable_reason "${TORTOISE_MODULE:-}") and captured nothing. Remedy: create that checkout's venv (uv sync) or set TORTOISE_SRC_DIR to a checkout with a working .venv"
      exit 0
    fi
  fi

  # #3963 / #17757: Antigravity has NO SessionEnd event — `Stop` fires after
  # every agent turn. Normal conversations therefore take the cheap local spool
  # (`session spool`: NO network call, NO early `_import_receipt_for` drop on
  # Turn 1, and a path-anchored stable id instead of per-turn `imp_<hash>`
  # churn when `conversationId` is absent); `session-start.sh` drains settled
  # sessions once idle. Synthetic `session verify` probes (`verify-*`, matching
  # `capture_spool.PROBE_SESSION_ID_PREFIX`) take `session capture` so the
  # verifier still exercises parsing and filing end-to-end. Fail-open stays: a
  # capture failure is a `capture-failure` breadcrumb, never a non-zero exit and
  # never a silent swallow.
  case "$CONVERSATION_ID" in
    verify-*) ARGS=(session capture --file "$TRANSCRIPT_PATH" --harness antigravity --session-id "$CONVERSATION_ID") ;;
    *)
      ARGS=(session spool --file "$TRANSCRIPT_PATH" --harness antigravity)
      [ -n "$CONVERSATION_ID" ] && ARGS+=(--session-id "$CONVERSATION_ID")
      ;;
  esac
  # Status 3 tells this worker the CLI handled transcript evidence, even
  # when a later observation superseded the failure and the slot stayed the same.
  export TORTOISE_ANTIGRAVITY_STOP_WORKER=1
  CAPTURE_OBSERVED_NS="$("$PARSE_PY" -I -c 'import time; print(time.time_ns())' 2>/dev/null || true)"
  _CAPTURE_RC=0
  if [ -n "$TORTOISE_BIN" ]; then
    _CAPTURE_ERR="$("$TORTOISE_BIN" "${ARGS[@]}" 2>&1)" || _CAPTURE_RC=$?
  else
    # The resolved module dir travels via ENV and is prepended INSIDE ``-c`` —
    # never string-interpolated into the source, and never via ``-m`` (#4314).
    _CAPTURE_ERR="$("$PYTHON_BIN" -c \
      'import sys; sys.path[:] = [p for p in sys.path if p not in ("", ".")]; sys.path.insert(0, sys.argv[1]); from tortoise.__main__ import main; raise SystemExit(main(sys.argv[2:]))' \
      "$TORTOISE_MODULE" "${ARGS[@]}" 2>&1)" || _CAPTURE_RC=$?
  fi
  if [ "$_CAPTURE_RC" -ne 0 ] && [ "$_CAPTURE_RC" -ne 3 ]; then
    # Mirror the CLI identity fallback even when its package cannot start.
    CONVERSATION_ID="$("$PARSE_PY" -I -c '
import hashlib
from pathlib import Path
import sys

session_id, transcript_path = sys.argv[1:]
if not session_id.strip() or session_id.startswith("session_demo_"):
    path = Path(transcript_path)
    try:
        anchor = str(path.resolve())
    except OSError:
        anchor = str(path)
    digest = hashlib.sha256(anchor.encode("utf-8")).hexdigest()[:12]
    session_id = f"{path.stem[:240]}-{digest}"
print(session_id)
' "$CONVERSATION_ID" "$TRANSCRIPT_PATH" 2>/dev/null || true)"
    _record_breadcrumb antigravity "capture failed: ${_CAPTURE_ERR:-no output}" capture-failure
  fi
  exit 0
}

if [ "${1:-}" = "--worker" ]; then
  _worker
fi

# ── The synchronous hook half: read stdin, persist, detach, answer in JSON ──
PAYLOAD="$(mktemp -t tortoise_antigravity_stop.XXXXXX 2>/dev/null)" || exit 0
if [ -z "$PAYLOAD" ]; then
  PAYLOAD="${TMPDIR:-/tmp}/tortoise_antigravity_stop.$$"
fi
cat > "$PAYLOAD" 2>/dev/null || { rm -f "$PAYLOAD" 2>/dev/null || true; exit 0; }

SELF="$0"
case "$SELF" in
  /*) : ;;
  *) SELF="$(cd "$(dirname "$0")" 2>/dev/null && pwd)/$(basename "$0")" ;;
esac

if [ -s "$PAYLOAD" ]; then
  TORTOISE_ANTIGRAVITY_PAYLOAD="$PAYLOAD" nohup "$SELF" --worker >/dev/null 2>&1 &
  disown 2>/dev/null || true
else
  # ⛔ AN EMPTY PAYLOAD IS NOT "NOTHING HAPPENED" — it is a run that captured
  # nothing, and it must say so. The worker's own empty-`IDLE` branch never sees
  # this case: with a 0-byte payload nothing is spawned, so without this the
  # run exits 0 in complete silence and `session verify` reads the install as
  # healthy while it files nothing. `_record_breadcrumb` is pure shell, so it
  # works here even when the reason the payload is empty is a missing `python3`.
  _record_breadcrumb antigravity \
    "the installed Antigravity Stop hook received an EMPTY stdin payload, so nothing was filed — the Stop payload is unverified (#15607 unknown 3) and an empty one is the shape to report, not to swallow"
  rm -f "$PAYLOAD" 2>/dev/null || true
fi

# The documented output contract: a JSON object on stdout, nothing else. Any
# `decision` other than "continue" allows the stop — this seam never keeps a
# conversation alive (capture is a side effect, not a reason to continue).
printf '{"decision":"allow"}\n'
exit 0
