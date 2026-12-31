#!/usr/bin/env bash
# tortoise-hook-version: 6
# Tortoise session capture + memory injection for Google Antigravity — SessionStart hook (#15607, #15820).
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
#      / cwd / hookEventName; `fullyIdle` + `terminationReason` belong to
#      `Stop`, not this event). The worker reads `conversationId` ONLY to pass
#      `--exclude-session-id` to the deferred drain (so the live conversation
#      is not replayed mid-session); it files nothing directly. The probe is
#      `session probe --harness antigravity`, which takes no conversation id.
#      An unreadable payload is not a failure here — it degrades to a drain
#      with no exclude id. The only breadcrumb this file writes is the
#      resolution failure below.
#   4. TOOL NAMESPACING. Tools from a directly-configured server are lazy-loaded
#      by default and reached through `call_mcp_tool`; a plugin's server is
#      namespaced. This seam writes the DIRECT config entry (no plugin), so the
#      prompt copy names the tool, not a client-specific spelling.
#
# ── THE EVENT ──────────────────────────────────────────────────────────────
# `SessionStart` fires ONCE when a conversation starts, BEFORE the first model
# invocation. Its stdout is PARSED AS JSON, and the only field this event
# documents on output is `injectSteps` (an optional array of steps to inject
# into the conversation) — there is no `decision` field here, that is `Stop`'s.
# So this script prints exactly `{"injectSteps": []}`: a valid object that
# injects nothing. Diagnostics go to the breadcrumb file (see
# `_record_breadcrumb`), never to stdout — a stray line would corrupt the
# conversation's first turn.
#
# ⛔ THIS IS THE PROBE + DEFERRED-DRAIN HALF, NOT AN IMMEDIATE CAPTURE: the
# session is not over, so filing THIS conversation here would capture a
# fragment. What this hook does file is OTHER sessions that have settled past
# the 15-minute idle floor (`session drain --min-idle-seconds 900`), excluding
# the live `conversationId`. The capture half is `session-end.sh` on `Stop`,
# which spools and owns the `fullyIdle` gate (this event has no such flag).
#
# ── WHY THIS HOOK DETACHES ─────────────────────────────────────────────────
# A `SessionStart` handler that performs the probe POST synchronously delays
# the conversation's first turn by the POST's duration. The hook therefore does
# the minimum a synchronous handler may do — read stdin into a temp file and
# hand off — and `nohup ... &` + `disown` the real worker. The Cursor seam
# (#3819) documents the same split for the same reason.
#
# Install once:
#   tortoise install antigravity        # this hook + its hooks.json registration
#
# The hook ALWAYS exits 0: a best-effort install beacon must never block or
# fail a conversation.

#
# ── WHAT THIS HALF DOES ────────────────────────────────────────────────────
# `SessionStart` fires once when a conversation starts, before the first model
# invocation. This seam uses it to fire the SERVER-VISIBLE install probe
# (`POST /v1/sessions/install-probe`, harness + timestamp only, zero
# conversation content) — the signal the dashboard's Memory-sources row reads as
# "waiting", and the only way the browser can know a local file was installed.
# It deliberately does NOT inject anything: `injectSteps` would put text into
# every new conversation, and a memory reflex is a product decision no session
# capture needs.
#
# The probe is best-effort and injects NOTHING: this script prints
# `{"injectSteps": []}` — the documented output field, empty — and nothing
# else. A diagnostic on stdout would corrupt the conversation's first turn, so
# diagnostics go to the breadcrumb file only.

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
  local receipt_dir crumb_dir stamp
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
  # JSON-escape the detail. A capture error is arbitrary server text and DOES
  # contain double quotes (the 504 body is ``{"detail":"…"}``), and #4848
  # splices FILESYSTEM PATHS in, where a backslash is legal — unescaped, either
  # one made the breadcrumb unparseable by `session verify` (measured #4714),
  # and an unparseable record reads as NO record, i.e. as a healthy install.
  # #4848 review: the escape itself now lives in ONE shared helper inside the
  # guard block (`_tortoise_json_escape`), so this seam and its siblings cannot
  # drift into "escaped here, raw a file over".
  local esc esc_harness
  esc="$(_tortoise_json_escape "$detail")"
  esc_harness="$(_tortoise_json_escape "$harness")"
  mkdir -p "$crumb_dir" 2>/dev/null || true
  # #5838: `capture-failure` keeps the historical ``<harness>.json``;
  # `install-inert` takes ``<harness>-install.json``. Decided from the KIND,
  # which is the one input both the writer and `session verify` agree on.
  # An unrecognised kind writes NOTHING.  The `*)` arm used to fall back to the
  # capture slot — the one carrying a live quota/network refusal, i.e. exactly
  # the collision #5838 exists to remove — and it did so silently.  `kind`
  # defaults to `install-inert` (``${3:-install-inert}``), so the 2-argument
  # callers above still take the install slot; this arm is reachable only by a
  # genuinely new kind, which must be given a slot deliberately.
  local crumb_file
  case "$kind" in
    capture-failure) crumb_file="$harness.json" ;;
    install-inert) crumb_file="$harness-install.json" ;;
    *) return 0 ;;
  esac
  # #5919: redirect the WHOLE write block. Bash opens redirections left to
  # right and reports a failed open of the STDOUT target BEFORE a trailing
  # `2>/dev/null` takes effect, so an unwritable target dir leaked the shell's
  # own error onto the worker's stderr. A block's stderr is established first.
  {
    printf '{\n  "harness": "%s",\n  "detail": "%s",\n  "recorded_at": "%s",\n  "kind": "%s"\n}\n' \
      "$esc_harness" "$esc" "$stamp" "$kind" \
      > "$crumb_dir/$crumb_file"
  } 2>/dev/null || true
}


_tortoise_inject_disabled() {
  case "${TORTOISE_INJECT:-}" in
    0|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]|[Oo][Ff][Ff]) return 0 ;;
  esac
  case "${TORTOISE_VOLUNTEER_DISABLE:-}" in
    1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn]) return 0 ;;
  esac
  return 1
}

_tortoise_antigravity_capture_enabled() {
  # #15816 / #15820: bidirectional decoupling — `tortoise record off --harness antigravity`
  # leaves session-start.sh installed for memory injection and sets
  # capture.harnesses.antigravity=false in ~/.tortoise/settings.json so the
  # capture probe is skipped while injection keeps running.
  local cfg="${HOME:-/nonexistent}/.tortoise/settings.json"
  if [ ! -f "$cfg" ]; then
    return 0
  fi
  local py="${PYTHON_BIN:-$(command -v python3 2>/dev/null || true)}"
  if [ -z "$py" ]; then
    return 1
  fi
  "$py" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json
try:
    d = json.loads(open(sys.argv[1], encoding="utf-8").read())
    v = d.get("capture", {}).get("harnesses", {}).get("antigravity")
    raise SystemExit(1 if v is False else 0)
except SystemExit:
    raise
except Exception:
    raise SystemExit(1)
' "$cfg" 2>/dev/null
}

_resolve_tortoise() {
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
}

# Read NOTHING out of stdin and print NOTHING: the probe's argv carries the
# harness, so this half only has to drain and discard the payload (the header
# explains why it reads no field), and its stdout must stay clean because
# `SessionStart` output is parsed as JSON (see the header).
_probe() {
  PAYLOAD="${TORTOISE_ANTIGRAVITY_PAYLOAD:-}"
  [ -n "$PAYLOAD" ] && [ -f "$PAYLOAD" ] || exit 0
  _resolve_tortoise
  _LIVE_CONV="${TORTOISE_ANTIGRAVITY_CONV_ID:-}"
  if [ -z "$_LIVE_CONV" ] && [ -s "$PAYLOAD" ]; then
    _WORKER_PY="${PYTHON_BIN:-$(command -v python3 2>/dev/null || true)}"
    if [ -n "$_WORKER_PY" ]; then
      _LIVE_CONV="$("$_WORKER_PY" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json
try:
    d = json.loads(open(sys.argv[1], encoding="utf-8", errors="replace").read())
    if isinstance(d, dict):
        v = d.get("conversationId")
        if isinstance(v, str):
            print(v.replace("\n", " ").replace("\t", " "))
except Exception:
    pass
' "$PAYLOAD" 2>/dev/null || true)"
    fi
  fi
  rm -f "$PAYLOAD" 2>/dev/null || true

  if ! _tortoise_antigravity_capture_enabled; then
    exit 0
  fi
  if [ -z "$TORTOISE_BIN" ] && [ -z "$TORTOISE_MODULE" ]; then
    _record_breadcrumb antigravity \
      "the installed Antigravity SessionStart hook could not resolve a tortoise module dir or binary, so no install probe was recorded"
    exit 0
  fi

  _HOOK_PATH="${BASH_SOURCE[0]}"
  _SEAM_NAME="$(basename "$(dirname "$(dirname "$_HOOK_PATH")")" 2>/dev/null || true)"
  _SEAM_ROOT="$(cd "$(dirname "$_HOOK_PATH")/.." 2>/dev/null && pwd || true)"
  [ "$_SEAM_NAME" = ".agents" ] \
    || _SEAM_NAME="$(basename "$_SEAM_ROOT" 2>/dev/null || true)"
  _GLOBAL_SEAM="$(cd "${HOME:-/nonexistent}/.gemini/config" 2>/dev/null && pwd || true)"
  if [ "$_SEAM_NAME" = ".agents" ] && [ -n "$_SEAM_ROOT" ]; then
    ARGS=(session probe --harness antigravity --scope workspace --dir "$_SEAM_ROOT")
  elif [ -n "$_SEAM_ROOT" ] && [ -n "$_GLOBAL_SEAM" ] \
    && [ "$_SEAM_ROOT" = "$_GLOBAL_SEAM" ]; then
    ARGS=(session probe --harness antigravity --scope global)
  else
    ARGS=(session probe --harness antigravity)
  fi
  if [ -n "$TORTOISE_BIN" ]; then
    "$TORTOISE_BIN" "${ARGS[@]}" >/dev/null 2>&1 || true
  else
    [ -n "$PYTHON_BIN" ] || exit 0
    "$PYTHON_BIN" -c \
      'import sys; sys.path[:] = [p for p in sys.path if p not in ("", ".")]; sys.path.insert(0, sys.argv[1]); from tortoise.__main__ import main; raise SystemExit(main(sys.argv[2:]))' \
      "$TORTOISE_MODULE" "${ARGS[@]}" >/dev/null 2>&1 || true
  fi
  # #3963 / #17757: deferred filing of settled Antigravity sessions (>=15 min
  # idle) while excluding the live conversation so later turns are not replayed.
  DRAIN_ARGS=(session drain --min-idle-seconds 900)
  [ -n "$_LIVE_CONV" ] && DRAIN_ARGS+=(--exclude-session-id "$_LIVE_CONV")
  if [ -n "$TORTOISE_BIN" ]; then
    "$TORTOISE_BIN" "${DRAIN_ARGS[@]}" >/dev/null 2>&1 || true
  elif [ -n "$PYTHON_BIN" ]; then
    "$PYTHON_BIN" -c \
      'import sys; sys.path[:] = [p for p in sys.path if p not in ("", ".")]; sys.path.insert(0, sys.argv[1]); from tortoise.__main__ import main; raise SystemExit(main(sys.argv[2:]))' \
      "$TORTOISE_MODULE" "${DRAIN_ARGS[@]}" >/dev/null 2>&1 || true
  fi
  exit 0
}

if [ "${1:-}" = "--worker" ]; then
  _probe
fi

PAYLOAD="$(mktemp -t tortoise_antigravity_start.XXXXXX 2>/dev/null)" || { printf '{"injectSteps": []}\n'; exit 0; }
if [ -z "$PAYLOAD" ]; then
  PAYLOAD="${TMPDIR:-/tmp}/tortoise_antigravity_start.$$"
fi
cat > "$PAYLOAD" 2>/dev/null || { rm -f "$PAYLOAD" 2>/dev/null || true; printf '{"injectSteps": []}\n'; exit 0; }

# Extract conversationId, rootConversationId, and cwd BEFORE spawning the
# background probe worker (which unlinks $PAYLOAD).
_PY_PARSE="$(command -v python3 2>/dev/null || true)"
_CONV_ID=""
_ROOT_CONV_ID=""
_CWD=""
if [ -s "$PAYLOAD" ] && [ -n "$_PY_PARSE" ]; then
  _META="$("$_PY_PARSE" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json
try:
    d = json.loads(open(sys.argv[1], encoding="utf-8", errors="replace").read())
    if isinstance(d, dict):
        cid = str(d.get("conversationId") or "").replace("\n", " ").replace("\t", " ")
        rid = str(d.get("rootConversationId") or "").replace("\n", " ").replace("\t", " ")
        cwd = str(d.get("cwd") or "").replace("\n", " ").replace("\t", " ")
        if not cwd:
            ws = d.get("workspacePaths")
            if isinstance(ws, list) and ws and isinstance(ws[0], str):
                cwd = ws[0].replace("\n", " ").replace("\t", " ")
        print(cid)
        print(rid)
        print(cwd)
except Exception:
    pass
' "$PAYLOAD" 2>/dev/null || true)"
  if [ -n "$_META" ]; then
    _CONV_ID="$(printf '%s\n' "$_META" | sed -n '1p')"
    _ROOT_CONV_ID="$(printf '%s\n' "$_META" | sed -n '2p')"
    _CWD="$(printf '%s\n' "$_META" | sed -n '3p')"
  fi
fi

SELF="$0"
case "$SELF" in
  /*) : ;;
  *) SELF="$(cd "$(dirname "$0")" 2>/dev/null && pwd)/$(basename "$0")" ;;
esac

if [ -s "$PAYLOAD" ]; then
  TORTOISE_ANTIGRAVITY_PAYLOAD="$PAYLOAD" TORTOISE_ANTIGRAVITY_CONV_ID="$_CONV_ID" nohup "$SELF" --worker >/dev/null 2>&1 &
  disown 2>/dev/null || true
else
  rm -f "$PAYLOAD" 2>/dev/null || true
fi

# ── Foreground SessionStart memory digest (#15820) ────────────────────────
# Verified live Antigravity protojson contract (hooks.md):
#   {"injectSteps": [{"systemMessage": {"systemMessage": "<digest>"}}]}
# Skip on kill-switch or child subagents (conversationId != rootConversationId).
if _tortoise_inject_disabled; then
  printf '{"injectSteps": []}\n'
  exit 0
fi
if [ -n "$_CONV_ID" ] && [ -n "$_ROOT_CONV_ID" ] && [ "$_CONV_ID" != "$_ROOT_CONV_ID" ]; then
  printf '{"injectSteps": []}\n'
  exit 0
fi

_resolve_tortoise
if [ -z "$TORTOISE_BIN" ] && [ -z "$TORTOISE_MODULE" ]; then
  printf '{"injectSteps": []}\n'
  exit 0
fi

_CTX_ARGS=(context --auto --harness antigravity)
if [ -n "$_CONV_ID" ]; then
  _CTX_ARGS+=("--session-id=${_CONV_ID}")
fi
if [ -n "$_CWD" ] && [ -d "$_CWD" ]; then
  _CTX_ARGS+=("--dir=${_CWD}")
fi

DIGEST=""
if [ -n "$TORTOISE_BIN" ]; then
  DIGEST="$("$TORTOISE_BIN" "${_CTX_ARGS[@]}" 2>/dev/null || true)"
elif [ -n "$PYTHON_BIN" ] && [ -d "${TORTOISE_MODULE:-}/tortoise" ]; then
  DIGEST="$("$PYTHON_BIN" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
sys.path.insert(0, sys.argv[1])
from tortoise.__main__ import main
raise SystemExit(main(sys.argv[2:]))
' "$TORTOISE_MODULE" "${_CTX_ARGS[@]}" 2>/dev/null || true)"
fi

if [ -z "$(printf '%s' "$DIGEST" | tr -d '[:space:]')" ]; then
  printf '{"injectSteps": []}\n'
  exit 0
fi

_EMIT_PY="${PYTHON_BIN:-$_PY_PARSE}"
if [ -z "$_EMIT_PY" ]; then
  printf '{"injectSteps": []}\n'
  exit 0
fi

export TORTOISE_AGY_DIGEST="$DIGEST"
"$_EMIT_PY" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json, os
digest = os.environ.get("TORTOISE_AGY_DIGEST", "").strip()
if not digest:
    print(json.dumps({"injectSteps": []}))
else:
    print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": digest}}]}))
' 2>/dev/null || printf '{"injectSteps": []}\n'
exit 0
