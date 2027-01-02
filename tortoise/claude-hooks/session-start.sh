#!/usr/bin/env bash
# tortoise-hook-version: 18
# Tortoise memory injection for Claude Code — SessionStart hook.
#
# The `tortoise-hook-version` marker above is the install-contract generation
# for this hook (see tortoise/hook_install.py). Bump it on ANY behavioural
# edit — `tortoise hooks status` and `tortoise doctor` read it to tell an
# already-installed copy it is stale.
#
# Install (once, per project):
#   mkdir -p .claude/hooks
#   cp tortoise/claude-hooks/session-start.sh .claude/hooks/session-start.sh
#   chmod +x .claude/hooks/session-start.sh
#   # then add to .claude/settings.json:
#   # #3754/#3803: an explicit timeout is set too — Claude Code's command-hook default
#   # on SessionStart is 600s, so a hung `tortoise context` would stall the session
#   # for 10 minutes; 60s bounds it. This comment used to say "~6× headroom over
#   # the measured path" — no SessionStart measurement ever backed that figure;
#   # the ratio is 60/9.26, the session-END measurement carried across events
#   # (#3803). The measured digest path is 3.40s cold / 2.1s warm against a
#   # populated embedded store, and the guard's 20s SessionStart floor — a
#   # PROJECT bound of 15s API wait + 3.4s measured cold start — is what keeps a
#   # too-small timeout from being shipped.
#   #   { "hooks": { "SessionStart": [{ "matcher": "", "hooks": [{ "type": "command", "command": ".claude/hooks/session-start.sh", "timeout": 60 }] }] } }
#
# The hook prints a Tortoise memory digest to stdout, which Claude Code
# injects into the session context automatically. It ALSO prints the local
# capture breadcrumb when one is present, so a capture that did not land is
# reported to the agent rather than only to the machine (#4041). If Tortoise
# isn't reachable (offline, not installed), it exits 0 so the session starts
# normally — silent only when there is no breadcrumb to report.

set -euo pipefail

# ── The interpreter guard (#4848) ─────────────────────────────────────────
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

# Claude Code passes the hook payload as JSON on stdin: `{session_id, transcript_path,
# source, ...}`. We need `session_id` for continuity/drain and `source` so a
# compaction SessionStart (`source=compact`) resets the continuity epoch and
# requests the bounded post-compaction refresh (#17970). Read it only when stdin
# is NOT a terminal, so running this script by hand cannot hang on `cat`.
STDIN_JSON=""
if [ ! -t 0 ]; then
  STDIN_JSON="$(cat 2>/dev/null || true)"
fi
HOOK_PY="$(command -v python3 || true)"
LIVE_SESSION_ID=""
HOOK_SOURCE=""
if [ -n "$STDIN_JSON" ] && [ -n "$HOOK_PY" ]; then
  PARSED_HOOK="$(printf '%s' "$STDIN_JSON" | "$HOOK_PY" -c '
import sys
# CWE-427: `python3 -c` puts the process cwd at sys.path[0], so a planted
# ./json.py in the session workspace would execute here at every SessionStart.
# `sys` is a builtin and cannot be shadowed, so importing it first is safe.
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json
try:
    d = json.load(sys.stdin)
    sid = d.get("session_id") if isinstance(d, dict) else ""
    if isinstance(sid, str):
        sid = sid.replace("\r", "").replace("\n", "").replace("\x00", "").replace("\t", "").strip()[:256]
    else:
        sid = ""
    src = d.get("source") if isinstance(d, dict) else ""
    if not isinstance(src, str):
        src = ""
    src = src.replace("\r", "").replace("\n", "").replace("\x00", "").replace("\t", " ").strip()[:64]
    print(sid + "\t" + src)
except Exception:
    print("\t")
' 2>/dev/null || true)"
  if [ -n "$PARSED_HOOK" ]; then
    case "$PARSED_HOOK" in
      *$'\t'*)
        LIVE_SESSION_ID="${PARSED_HOOK%%$'\t'*}"
        HOOK_SOURCE="${PARSED_HOOK#*$'\t'}"
        ;;
      *)
        LIVE_SESSION_ID="$PARSED_HOOK"
        HOOK_SOURCE=""
        ;;
    esac
  fi
fi

# ── The ONE HOME-scoped local-state derivation (#3797) ───────────────────
# The two HOME-scoped writers in THIS script — the capture-error breadcrumb
# and the hook-run observation — resolve their directory here, so they cannot
# disagree about where the state tree is.  FIVE sibling hooks still carry their
# own copies of this surgery and must be kept in step BY HAND: `session-end.sh`
# and `session-turn.sh` in this directory, `volunteer-turn.sh`,
# `codex-hooks/session-end.sh` and `cursor-hooks/session-end.sh`.  This helper
# is the only one of the six that also drops a trailing `/.` — the copies do
# not — so a `TORTOISE_IMPORT_RECEIPT_DIR` ending in `/.` still splits them.
# That residual is the #4373 duplication, tracked in #5503 (with the measured
# per-copy matrix, the receipt writer/reader empty-override split, and the
# fallible-derivation traceback); a sourced shared snippet would close it, and
# until then the copies are what the comment above must not overstate.
# The subtle half is the base: `$TORTOISE_IMPORT_RECEIPT_DIR` names the
# RECEIPT dir, so the base is its `.parent`, and that must match pathlib's
# `Path(x).parent` — a TRAILING SLASH is dropped first (a bare `${x%/*}`
# leaves `…/import-receipts/` → `…/import-receipts`, the #4373 false-PROVEN),
# a trailing `/.` is dropped too (pathlib reads `Path('/a/b/.')` as `/a/b`,
# whose parent is `/a`, while `${x%/*}` would say `/a/b` — reader and writer
# would then look in two different trees for the SAME run), and a slash-less
# relative value has no parent at all.
_tortoise_state_dir() {
  local leaf="$1" receipt_dir
  receipt_dir="${TORTOISE_IMPORT_RECEIPT_DIR:-${HOME:-/nonexistent}/.tortoise/import-receipts}"
  while :; do
    case "$receipt_dir" in
      "/") break ;;
      */) receipt_dir="${receipt_dir%/}" ;;
      */.) receipt_dir="${receipt_dir%/.}" ;;
      *) break ;;
    esac
    if [ -z "$receipt_dir" ]; then receipt_dir="/"; fi
  done
  case "$receipt_dir" in
    */*) printf '%s' "${receipt_dir%/*}/$leaf" ;;
    *) printf '%s' "$leaf" ;;
  esac
}

# ── The local capture-error breadcrumb ───────────────────────────────────
# Mirrors `tortoise.__main__._record_capture_error` (same file layout, same
# `TORTOISE_IMPORT_RECEIPT_DIR` override) for the one case that helper cannot
# cover: the module dir did not resolve, so the Python helper is unreachable.
# A hook that injects nothing must leave EVIDENCE, never silence (#4314).
# Best-effort: a breadcrumb write can never break the exit-0 contract.
_record_breadcrumb() {
  # PURE SHELL, no python3: this is also the evidence path for the "resolved a
  # module dir but found no interpreter" branch, which is reached BECAUSE
  # python3 is missing — a python3-written breadcrumb could never run there.
  # The ``install-inert`` kind marks this as the INSTALL leg's own evidence and
  # keeps it distinguishable from a ``sessions import`` capture failure, which
  # writes ``kind: capture-failure`` (#4314). #5838: the two kinds now occupy
  # SEPARATE slots, so this writer never touches the ``capture-failure`` file
  # and cannot destroy a live quota/network refusal — the ``-install`` suffix
  # is the slot's own name, and `session verify` reads it back from the same
  # one. Best-effort: a breadcrumb write can never break the exit-0 contract.
  # `$3` is the timestamp, when the caller already computed one for the
  # rendered payload — so the record and what the agent is told cannot disagree
  # by a second (#4041). Absent, it is computed here as before.
  local harness="$1" detail="$2" stamp="${3:-}"
  # #4848: the refusal now splices a FILESYSTEM PATH into `detail`, so an
  # unescaped backslash or quote would make the record unparseable — and an
  # unparseable breadcrumb reads as NO breadcrumb, i.e. as a healthy install.
  # One escaper, shared by every seam (it lives in the guard block above).
  harness="$(_tortoise_json_escape "$harness")"
  detail="$(_tortoise_json_escape "$detail")"
  # The directory derivation lives in `_tortoise_state_dir` — ONE derivation
  # for the two HOME-scoped writers in this script (#3797), including the
  # trailing-slash, trailing-`/.` and slash-less cases.
  local crumb_dir
  crumb_dir="$(_tortoise_state_dir capture-errors)"
  [ -n "$stamp" ] || stamp="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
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

# ── Reading the breadcrumb BACK to the agent (#4041) ─────────────────────
# The two breadcrumb writers above and in `tortoise.__main__` wrote a file that
# NOTHING read back: the user's agent was never told that memory had stopped
# being filed. The owner ruled the agent SESSION is the primary surface (the
# dashboard was explicitly rejected), so the payload below is printed to
# stdout, which Claude Code injects into the session context.
#
# ONE four-line payload PER RECORD, two renderers, because the two `kind`
# values have different reachability:
#
#   code: install-inert  -> PURE SHELL (`_render_breadcrumb_inert`), which owns
#          BOTH that record's payload and its recovery text. This record is
#          reached BECAUSE the interpreter or the module dir could not be
#          resolved, so a Python-only renderer could never report it.
#   code: capture-failure -> Python (`tortoise.capture_breadcrumb`), which sends
#          the detail through `tortoise.security.redact_secrets` — an error
#          string can carry a token. This record is always written by Python,
#          so the interpreter IS available on this path.
#
# #5838: the two kinds live in SEPARATE slots — `capture-failure` in
# `capture-errors/<harness>.json`, `install-inert` in
# `capture-errors/<harness>-install.json` — so an inert install can no longer
# overwrite a live quota/network refusal. The payload is assembled by THIS
# script and MAY carry BOTH facts: a machine can be over quota AND have a moved
# checkout, which are independent claims, and neither is picked over the other.
# The two STALE-source rules are deliberate: a stale `install-inert` record is
# never rendered on the resolved path (`render_file` refuses that kind), and a
# stale `capture-failure` record is cleared by the writer on a 2xx.
#
# ⛔ The recovery text is factual/available-actions, NEVER imperatives — this is
# VENDOR-MANDATED, not style. Claude Code's hook documentation warns that
# output framed as out-of-band system commands trips Claude's prompt-injection
# defences, which makes Claude surface the text to the user instead of treating
# it as injected context. `Recovery: `tortoise session drain` retries now` is
# right; `Run `tortoise session drain` now` costs the payload its injection.
# Do not "fix" this into imperatives.
#
# The exit-0 contract is inviolable: no breadcrumb file -> no output at all.
# The capture payload is BUFFERED and printed only when the renderer exits 0, so
# a renderer that fails — including one that writes partial output and THEN
# exits non-zero — contributes NOTHING to the session context. `set -euo
# pipefail` is active, so every stage is guarded and each function returns 0.

# The INSTALL-leg renderer. PURE SHELL, no python3 — the branch is reached
# because the interpreter or module dir did not resolve. The `detail` and stamp
# are the exact ones just written by `_record_breadcrumb`, so there is nothing
# to parse back out of the file. Those details are fixed self-authored strings
# with NO user content, so the redaction the Python half performs is not needed
# here — said explicitly so its absence cannot be read as an oversight.
_render_breadcrumb_inert() {
  local harness="$1" detail="$2" stamp="$3" recovery="$4"
  printf 'code:     install-inert\n' || true
  printf 'what:     Tortoise memory for this project has NOT been filed since %s. %s capture is affected.\n' \
    "$stamp" "$harness" || true
  printf 'why:      %s\n' "$detail" || true
  # ⛔ THE RECOVERY IS PER-BRANCH, NOT A CONSTANT (#4041 review round 3, P2). This
  # renderer serves TWO inert branches with DIFFERENT causes, and the hard-coded
  # sentence named the first one in both: branch 2's `why:` says a module dir WAS
  # resolved and only `python3` was missing, while its `next:` said the module dir was
  # NOT resolved and told the reader to run `tortoise hooks upgrade` — a payload that
  # contradicted itself and prescribed the wrong remedy. The caller passes the clause
  # that matches its own cause, so `why:` and `next:` cannot disagree.
  printf 'next:     Recovery: %s\n' "$recovery" || true
  return 0
}

# The CAPTURE-leg renderer. The record's `kind` is decided IN PYTHON by
# `render_file`, which parses the record as JSON and returns nothing for any
# kind but `capture-failure`. A `sed`/`head` gate here would be a second,
# weaker parser: it would silently DISCARD a compact single-line record (the
# writer's `indent=2` is not a contract) — reintroducing the exact "nobody is
# told" defect #4041 exists to fix — and it would disable the whole feature
# wherever `sed`/`head` are absent, even though the interpreter this half exists
# to use IS present. An `install-inert` record is owned by
# `_render_breadcrumb_inert`; a STALE one reaching this path renders nothing
# because Python refuses the kind.
_render_capture_failure_breadcrumb() {
  local harness="$1" crumb py payload
  crumb="$(_tortoise_state_dir capture-errors)/$harness.json"
  [ -f "$crumb" ] || return 0
  py="${PYTHON_BIN:-$(command -v python3 || true)}"
  [ -n "$py" ] || return 0
  # Same CWE-427 posture as every other embedded block here: drop the process
  # cwd, then prepend the resolved module dir from ARGV (never `-m`, never
  # string-interpolated). An EMPTY module dir falls back to the installed
  # package on `sys.path`; if neither is importable the `|| return 0` below
  # makes this a silent no-op, never a broken session start.
  #
  # ATOMIC: capture the payload and print it ONLY on exit 0. A renderer that
  # writes partial output and THEN fails would otherwise inject garbage into
  # the session context at rc 0. `local payload="$(...)"` would MASK that exit
  # status (`local` always returns 0), so the assignment is deliberately a
  # separate command carrying its own guard.
  payload="$("$py" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
from tortoise.capture_breadcrumb import render_file
sys.stdout.write(render_file(sys.argv[2]))
' "${TORTOISE_MODULE:-}" "$crumb" 2>/dev/null)" || return 0
  [ -n "$payload" ] || return 0
  # ⛔ The trailing newline is LOAD-BEARING, not cosmetic. Command substitution
  # strips EVERY trailing newline, so `printf '%s'` would glue the payload's
  # last line (`next: …`) onto the memory digest's first line — `tortoise
  # context` writes to this SAME stdout immediately below — corrupting the
  # recovery line AND stopping the digest header from being a Markdown heading.
  printf '%s\n' "$payload" || true
  return 0
}

# ── The hook-run observation (#3797) ─────────────────────────────────────
# An installed-but-UNCONFIGURED hook used to leave nothing anywhere: the
# credential gate refuses `session probe` before any request is dispatched,
# the server route (`POST /v1/sessions/install-probe`) is auth-gated, and
# this script DISCARDED the probe's exit status — so "installed and ran" was
# indistinguishable from "not installed", on every surface.
#
# This is the hook's OWN observation that it ran, and the hook is the only
# faithful witness (`tortoise session probe` is also invoked by hand and by
# other harnesses).  It carries no credential and no content — harness,
# timestamp, and the probe's outcome — and it is read by the
# credential-free `tortoise hooks status`.  PURE SHELL, no python3: one call
# site is the branch reached BECAUSE the interpreter is missing.  Best-effort:
# a failed write can never break the exit-0 contract.
#
# `$2` is the probe outcome (did the SERVER accept it) and `$3` is the
# probe's exit status, printed VERBATIM — so a branch that never probed
# passes the bare JSON token `null`, never an interpolated empty string
# (`"probe_rc": ""` is invalid JSON and would read back as "no run").
_record_hook_run() {
  local harness="$1" recorded="$2" rc="$3" run_dir stamp
  run_dir="$(_tortoise_state_dir hook-runs)"
  stamp="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
  mkdir -p "$run_dir" 2>/dev/null || true
  # #5919: see _record_breadcrumb — a block redirect keeps the failed open of
  # the stdout target off the hook's stderr.
  {
    printf '{\n  "harness": "%s",\n  "kind": "hook-run",\n  "recorded_at": "%s",\n  "probe_recorded": %s,\n  "probe_rc": %s\n}\n' \
      "$harness" "$stamp" "$recorded" "$rc" \
      > "$run_dir/$harness.json"
  } 2>/dev/null || true
}

# ── Discovery, resolved EXACTLY ONCE (#3796) ─────────────────────────────
# `TORTOISE_BIN` / `TORTOISE_MODULE` / `PYTHON_BIN` are the WHOLE of discovery:
# the binary, the module dir, and the interpreter the two best-effort steps
# below need.  All three are initialised HERE, before any use, so no branch can
# dereference an unset variable under `set -u`.  That safety is now
# INITIALISATION, not a control-flow accident in which an earlier branch
# happened to have assigned one of them: before #3796 `PYTHON_BIN` had no
# top-level initialiser at all — it was assigned only inside the digest branch,
# so the probe block re-derived it with a second interpreter lookup, and the
# drain re-checked it with `${PYTHON_BIN:-…}`.  A single-sided change to the
# discovery predicate (say, honouring a `TORTOISE_BIN` override in one block
# only) would then have dereferenced it unset.
#
# Resolving once also removes the SECOND binary lookup the probe block used to
# run, which let discovery disagree with itself: the digest and the beacon now
# provably execute the SAME binary, and neither can be re-pointed by a PATH
# change mid-script.
TORTOISE_BIN=""
TORTOISE_MODULE=""
PYTHON_BIN="${PYTHON_BIN:-}"
# #4848: `PYTHON_BIN` from the ENVIRONMENT is an explicit operator override and
# is honoured as-is (never probed). The RESOLVED fallback below is probed.

_resolve_discovery() {
  # Prefer a local install; fall back to the installer's recorded checkout.
  # #4848: a `tortoise` on PATH is only as usable as the interpreter its console
  # script names on `#!` — PROBED, not assumed, because a stale venv's script
  # names an interpreter that may no longer exist or be too old.
  TORTOISE_BIN="$(command -v tortoise || true)"
  TORTOISE_UNUSABLE_BIN=""
  if [ -n "$TORTOISE_BIN" ] && ! _tortoise_bin_qualifies "$TORTOISE_BIN"; then
    TORTOISE_UNUSABLE_BIN="$TORTOISE_BIN"
    TORTOISE_BIN=""
  fi
  # A candidate module dir is accepted ONLY when it actually holds a
  # `tortoise/` package. Candidate order: $TORTOISE_SRC_DIR, the installer's
  # recorded module dir, then `../..` — the LAST resort, because from an
  # installed hook that is `$HOME`, which is not a checkout (#4314). A
  # candidate that HOLDS the package but cannot be RUN is skipped too, so the
  # loop can still reach a later, usable one (#4848) — and the first such
  # candidate is remembered so the refusal can NAME it.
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
  # Resolved UNCONDITIONALLY, not only on the module-dir path: the digest and
  # the beacon must agree on which interpreter they use, and every later reader
  # (the breadcrumb renderer, the drain) may then rely on it being set.
  # #4848: an interpreter too old to import the package is no interpreter at
  # all for this seam, so it is not resolved — the refusal below names it. The
  # checkout's OWN venv wins over the ambient `python3`: it owns the package's
  # dependencies (#2385). #4848 review: the interpreter comes from
  # `_tortoise_dir_python` — the SAME precedence `_tortoise_dir_runnable`
  # accepted the candidate on — so a dir the guard just blessed can never be
  # refused here for want of an interpreter.
  if [ -z "$PYTHON_BIN" ]; then
    PYTHON_BIN="$(_tortoise_dir_python "${TORTOISE_MODULE:-}" || true)"
  fi
  return 0
}
_resolve_discovery
# #4848 review: a candidate the loop just ACCEPTED on its console script must be
# the thing this seam RUNS. `_tortoise_dir_runnable` accepts `$dir/.venv/bin/
# tortoise` even when its `#!` is not python (an UNKNOWN interpreter is never
# refused), so resolving only the PATH lookup + an interpreter left that
# leg unexecuted: the loop broke on the accepted candidate and the seam then
# refused it — instead of running it, or skipping to a later candidate. The
# other seams (codex/cursor session-end, volunteer-turn, cursor session-start)
# already resolve from the module dir; these three did not.
if [ -z "$TORTOISE_BIN" ] && [ -n "${TORTOISE_MODULE:-}" ] \
   && _tortoise_bin_qualifies "$TORTOISE_MODULE/.venv/bin/tortoise"; then
  TORTOISE_BIN="$TORTOISE_MODULE/.venv/bin/tortoise"
fi
if [ -z "$TORTOISE_BIN" ] && [ -z "$TORTOISE_MODULE" ]; then
  # One stamp for the record AND the rendered payload, so they cannot disagree
  # by a second (#4041).
  INERT_STAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
  # #4848: a dir (or a `tortoise` binary) that WAS found but cannot be run is a
  # DIFFERENT cause with a different remedy — say which, and name the
  # interpreter, so the report stops pointing at `datetime`.
  if [ -n "$TORTOISE_UNUSABLE_DIR" ]; then
    INERT_DETAIL="the installed Claude session-start hook resolved a tortoise source dir at $TORTOISE_UNUSABLE_DIR but $(_tortoise_unusable_reason "$TORTOISE_UNUSABLE_DIR") and injected nothing"
    INERT_RECOVERY='that checkout has no interpreter this hook can run: create its venv (`uv sync --extra embeddings --extra parity` in it), or point `TORTOISE_SRC_DIR` at a checkout that has one; `tortoise hooks status` reports the drift. Memory is not filed until the seam can run it.'
  elif [ -n "$TORTOISE_UNUSABLE_BIN" ]; then
    INERT_DETAIL="the installed Claude session-start hook found a tortoise binary at $TORTOISE_UNUSABLE_BIN but the interpreter on its #! line cannot run it (tortoise needs Python $_TORTOISE_MIN_PY+), and injected nothing"
    INERT_RECOVERY='that `tortoise` console script names an interpreter that is missing or too old: reinstall it (`uv tool install --force .`), or point `TORTOISE_SRC_DIR` at a checkout that has a working `.venv`; memory is not filed until one is there.'
  else
    INERT_DETAIL="the installed Claude session-start hook could not resolve a tortoise module dir (checked TORTOISE_SRC_DIR, \$HOME/.tortoise/hook-src-dir, and ../..), found no tortoise binary, and injected nothing"
    INERT_RECOVERY='`tortoise hooks upgrade` reinstalls this hook; `tortoise hooks status` reports the drift. The seam resolved no tortoise module dir, and memory is not filed until it does.'
  fi
  _record_breadcrumb claude "$INERT_DETAIL" "$INERT_STAMP"
  # #5838: report the INDEPENDENT capture-failure fact too, when a Python
  # renderer is reachable. The two slots are read separately on purpose: the
  # install-inert record just written is the CURRENT run's evidence, while the
  # capture-failure record is a different cause that #5838 exists to preserve.
  # Best-effort — with no importable `tortoise` this prints nothing (see the
  # renderer), and the agent still gets the install-inert block below.
  _render_capture_failure_breadcrumb claude
  # #4041: tell the AGENT, not only the machine. `install-inert` is rendered
  # pure shell, because THIS branch is reached with no interpreter to run
  # Python with.
  _render_breadcrumb_inert claude "$INERT_DETAIL" "$INERT_STAMP" \
    "$INERT_RECOVERY"
  # #3797: the hook RAN — record that too, so the install is not reported as
  # never-ran.  No probe was attempted, hence the bare `null`.
  _record_hook_run claude false null
  exit 0
fi
# #4041: read a `capture-failure` breadcrumb left by a previous capture back to
# the agent, before the digest. It renders NOTHING when no breadcrumb is
# present. It deliberately ignores a STALE `install-inert` record — that kind
# is refused by Python (`_render_capture_failure_breadcrumb`), and its own slot
# is read by `session verify`, not here. In the inert branch ABOVE it has
# already run (#5838), so both facts can reach the agent.
_render_capture_failure_breadcrumb claude
# The interpreter gate is now a standalone guard rather than the outer arm of
# the digest branch: with discovery resolved once, "a module dir resolved but no
# interpreter" is a property of the RESOLUTION, not of which step is running.
if [ -z "$TORTOISE_BIN" ] && [ -z "$PYTHON_BIN" ]; then
  # Same one-stamp pattern as the branch above (#4041): this branch is the
  # one reached with no interpreter the seam can run, so the renderer must be
  # shell.
  # #4848: the cause is SPLICED from the guard, so a wrong-version interpreter
  # is reported as a wrong interpreter (with its version and path) instead of
  # as an absent one — the phrase "found no python3 interpreter" is what the
  # no-interpreter case yields.
  INERT_DETAIL="the installed Claude session-start hook resolved a tortoise module dir but $(_tortoise_unusable_reason "${TORTOISE_MODULE:-}") and injected nothing"
  INERT_STAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
  _record_breadcrumb claude "$INERT_DETAIL" "$INERT_STAMP"
  _render_breadcrumb_inert claude "$INERT_DETAIL" "$INERT_STAMP" \
    "a python3 interpreter at $_TORTOISE_MIN_PY or newer is what the capture half needs (the hook probes it with command -v python3 and refuses an older one), and memory is not filed until one is there: create that checkout a venv (uv sync --extra embeddings --extra parity inside it), or set TORTOISE_SRC_DIR to a checkout that has one."
  # #3797: same as the other inert branch — the hook ran, the probe did not.
  _record_hook_run claude false null
  exit 0
fi

# ── Step 1: the memory digest — BEST-EFFORT, stdout IS the injection ─────
# #3755: the digest must never short-circuit this script, because the
# install-probe beacon is independent of it.  `|| exit 0` here (before #3755)
# skipped the probe whenever the embedded store was busy, silently dropping
# install telemetry.  The `|| true` is belt-and-braces only: the function ends
# with an explicit `return 0` below, so no digest outcome can reach the
# caller's exit status by either route.
# The resolved module dir travels via ARGV and is prepended INSIDE ``-c`` AFTER
# the process cwd is dropped from sys.path — never via ``-m`` (CPython
# prepends the process CWD ahead of PYTHONPATH for ``-m``, so a planted
# ``tortoise/`` package in the workspace would execute as the user, CWE-427)
# and never string-interpolated into the source.
_tortoise_inject_disabled() {
  case "${TORTOISE_INJECT:-}" in
    0|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]|[Oo][Ff][Ff]) return 0 ;;
  esac
  case "${TORTOISE_VOLUNTEER_DISABLE:-}" in
    1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn]) return 0 ;;
  esac
  return 1
}

_tortoise_claude_capture_enabled() {
  # #15816: bidirectional decoupling — `tortoise record off --harness claude`
  # leaves session-start.sh installed (for session-start memory injection) and
  # sets capture.harnesses.claude=false in ~/.tortoise/settings.json so probe
  # and drain are skipped while injection keeps running.
  local cfg="${HOME:-/nonexistent}/.tortoise/settings.json"
  if [ ! -f "$cfg" ]; then
    return 0
  fi
  local py="${PYTHON_BIN:-$(command -v python3 2>/dev/null || true)}"
  # Fail CLOSED: settings exist but there is no interpreter to read them, so
  # the user's `record off --harness claude` cannot be confirmed — treat the
  # probe as disabled rather than firing past an explicit opt-out (#16791).
  if [ -z "$py" ]; then
    return 1
  fi
  "$py" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import json
try:
    d = json.loads(open(sys.argv[1], encoding="utf-8").read())
    v = d.get("capture", {}).get("harnesses", {}).get("claude")
    raise SystemExit(1 if v is False else 0)
except SystemExit:
    raise
except Exception:
    # An unreadable/malformed settings file cannot confirm `record off`:
    # fail CLOSED so the probe never fires past an unconfirmable gate.
    raise SystemExit(1)
' "$cfg" 2>/dev/null
}

_run_digest() {
  # 0ms kill-switch fast-path (#15816): skips ONLY the digest; probe + drain
  # stay decoupled and still run when capture is enabled.
  if _tortoise_inject_disabled; then
    return 0
  fi
  local _ctx_args=("context" "--auto" "--harness" "claude")
  if [ -n "${LIVE_SESSION_ID:-}" ]; then
    _ctx_args+=("--session-id=${LIVE_SESSION_ID}")
  fi
  # #17970: a compaction SessionStart re-injects the bounded critical
  # goals/decisions refresh (and resets the continuity epoch if PreCompact did
  # not run) instead of relying on the pre-compaction delivery ledger.
  if [ "${HOOK_SOURCE:-}" = "compact" ]; then
    _ctx_args+=("--compaction-refresh")
  fi
  if [ -n "$TORTOISE_BIN" ]; then
    "$TORTOISE_BIN" "${_ctx_args[@]}" 2>/dev/null || true
  elif [ -n "$PYTHON_BIN" ] && [ -d "${TORTOISE_MODULE:-}/tortoise" ]; then
    "$PYTHON_BIN" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
sys.path.insert(0, sys.argv[1])
from tortoise.__main__ import main
raise SystemExit(main(sys.argv[2:]))
' "$TORTOISE_MODULE" "${_ctx_args[@]}" 2>/dev/null || true
  fi
  # ALWAYS 0.  The digest is a best-effort CONTRIBUTOR to a session start, so
  # neither of its failure modes may reach the caller's exit status.
  return 0
}

# ── Step 2: the install-probe beacon — BEST-EFFORT, stdout SUPPRESSED ────
# Whether this machine can attempt the probe at all, decided against the ONE
# resolution above so the dispatch site and the runner cannot disagree about
# reachability.
_probe_reachable() {
  if [ -n "$TORTOISE_BIN" ]; then
    return 0
  fi
  [ -n "$PYTHON_BIN" ] && [ -d "${TORTOISE_MODULE:-}/tortoise" ]
}

# The beacon itself.  It writes NO stdout of its own, and the dispatch site
# redirects both streams to /dev/null regardless: the digest's stdout is the
# INJECTION channel, so a byte of probe output on it would be injected into the
# session context as if it were memory (#3796 acceptance criterion).  Its EXIT
# STATUS is the payload — the backgrounded call site reaps it with `wait`, which
# is how the #3797 outcome survives the dispatch being concurrent.
_run_probe() {
  if [ -n "$TORTOISE_BIN" ]; then
    "$TORTOISE_BIN" session probe --harness claude
  else
    # Reached only through `_probe_reachable`, which has already established
    # that PYTHON_BIN is set and TORTOISE_MODULE holds a `tortoise/` package.
    "$PYTHON_BIN" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
sys.path.insert(0, sys.argv[1])
from tortoise.__main__ import main
raise SystemExit(main(["session", "probe", "--harness", "claude"]))
' "$TORTOISE_MODULE"
  fi
}

# #1727 Slice 2 (Task 14, T2-P1): install-probe beacon.
#
# The dashboard cannot stat the user's filesystem — "is the capture hook
# installed?" is answered by a probe the installed artifact itself fires:
# POST /v1/sessions/install-probe with the harness name (harness + timestamp
# ONLY — zero conversation content), recording install_probe_claude on the
# team's onboarding state. The server is reached via the .tortoise config's
# TORTOISE_API_URL (self-hosted routing pin — never a hardcoded hosted host).
# Best-effort: no config / unreachable API → exit 0 silently (the session
# start digest must never be blocked by the probe). The probe is NOT
# consent-gated — it's install telemetry; the dashboard reads it for the
# off → install-pending → waiting → active 4-state before/independent of
# consent.
#
# #3796 — DISPATCH ORDER, and why it is not the textual order.  This beacon is
# DISPATCHED FIRST, then the digest runs, then the beacon is REAPED.  Before
# #3796 the digest ran to completion in the foreground and the probe started
# only after it returned, so the POST was serialized behind a step whose runtime
# this script does not bound (#3755 closed the exit-STATUS coupling; the
# latency/hang channel is this issue).  A live-but-slow embedded store can
# outlive the harness's SessionStart bound, and a harness that kills a slow hook
# kills the beacon with it — the same "busy store reports capture not
# installed" symptom family, through the channel `|| true` cannot close.
# Backgrounding the POST makes the wall clock `max(digest, probe)` instead of
# `digest + probe`, guarantees the beacon is on the wire before the digest can
# spend its first second, and lets neither phase starve the other.
# Concurrency is SAFE here only because the probe's stdout and stderr are BOTH
# suppressed at this call site: the digest's stdout is the injection channel, so
# the two cannot interleave bytes into it (pinned by
# `tests/test_3796_probe_not_serialized.py`).
# The probe deliberately does NOT join the drain below in the `nohup … &`
# fire-and-forget shape: its OUTCOME is the payload #3797 requires, and a
# detached child cannot report one.
# #3797: the outcome of this attempt is RECORDED, not discarded.  These two
# are initialised HERE — before the branch — so `set -u` cannot bite and a
# branch that probes nothing can never read as accepted; a probe
# that never ran leaves `probe_rc` as the bare JSON token `null`.
_CLAUDE_CAPTURE_ON=1
if ! _tortoise_claude_capture_enabled; then
  _CLAUDE_CAPTURE_ON=0
fi

PROBE_RECORDED=false
PROBE_RC=null
# Initialised even when nothing is dispatched, so the `[ -n "$PROBE_PID" ]`
# gate below is a check on a DEFINED value under `set -u`, not a lucky one.
PROBE_PID=""
# Discovery is NOT re-run here (#3796): `TORTOISE_BIN` / `PYTHON_BIN` /
# `TORTOISE_MODULE` were resolved exactly once, above.
if [ "$_CLAUDE_CAPTURE_ON" -eq 1 ] && _probe_reachable; then
  # Mirror of the pre-existing "attempted" sentinel: a SUCCESS leaves it `0`,
  # and only a failure overwrites it with the observed status below.  A probe
  # that was never dispatched stays `null`.
  PROBE_RC=0
  _run_probe >/dev/null 2>&1 &
  PROBE_PID=$!
fi

# The memory digest, in the FOREGROUND — its stdout IS what Claude Code
# injects, so it must not be redirected.  Because the beacon above writes to
# /dev/null, running it concurrently cannot corrupt this stream.
_run_digest

# Reap the beacon.  `wait` is the ONLY channel for the probe's outcome — the
# background subshell cannot assign to a parent variable — and it is guarded
# (`set -euo pipefail` is active; a bare failing `wait` would end the script and
# break the exit-0 contract).  The `else` arm reads `$?` first, which is the
# status of the failed `wait` itself, never of an intervening command.
if [ -n "$PROBE_PID" ]; then
  if wait "$PROBE_PID"; then
    PROBE_RECORDED=true
  else
    PROBE_RC=$?
  fi
fi
# The hook's own observation that it ran, with the probe's outcome (#3797).
# Best-effort: this can never change the exit-0 contract below.
_record_hook_run claude "$PROBE_RECORDED" "$PROBE_RC"

# #3963: the REPLAY OPPORTUNITY. Skipped when Claude capture is turned off
# (`tortoise record off --harness claude`, #15816).
if [ "$_CLAUDE_CAPTURE_ON" -ne 1 ]; then
  exit 0
fi

# #3963: the REPLAY OPPORTUNITY. An interrupted or laptop-closed session left
# its turns in the local capture spool (~/.tortoise/capture-spool) — the
# SessionEnd hook is not guaranteed to have run (Claude Code cancels it at its
# ~1.5s default — #3754 — and a killed process fires no hook at all). The
# per-turn session-turn.sh hook is what put them there; this files them now, at
# session start, before the new session produces a turn. BEST-EFFORT + BACKGROUNDED: a large replay must never spend the
# SessionStart budget on network retries, and it must never block the session.
#
# `--exclude-session-id "$LIVE_SESSION_ID"`: the drain must never file the
# session that is LIVE right now. `--resume` / `/clear` / a compaction reuses
# the session id, so a mid-conversation capture of it is already on the spool;
# filing it makes the server REPLAY it (extraction is skipped once a session
# exists), which stores the session while permanently losing its extraction.
# The drain files OTHER sessions only — the final flush (SessionEnd) files the
# live one.
EXCLUDE_ARGS=()
if [ -n "$LIVE_SESSION_ID" ]; then
  EXCLUDE_ARGS=(--exclude-session-id "$LIVE_SESSION_ID")
fi
if [ -n "$TORTOISE_BIN" ]; then
  nohup "$TORTOISE_BIN" session drain ${EXCLUDE_ARGS[@]+"${EXCLUDE_ARGS[@]}"} >/dev/null 2>&1 &
elif [ -n "${PYTHON_BIN:-}" ] && [ -d "${TORTOISE_MODULE:-}/tortoise" ]; then
  # CWE-427: the `-c` source is SINGLE-quoted and the module dir travels as an
  # argv ELEMENT — never string-interpolated (a quote in the path must not
  # inject code). `-c` puts the process cwd at sys.path[0], so the cwd is
  # dropped before any non-builtin import: a planted ./json.py in the agent's
  # workspace would otherwise execute as the user. `sys` is a builtin and
  # cannot be shadowed, so importing it first is safe.
  if [ ${#EXCLUDE_ARGS[@]} -gt 0 ]; then
    nohup "$PYTHON_BIN" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
sys.path.insert(0, sys.argv[1])
from tortoise.__main__ import main
raise SystemExit(main(["session", "drain", "--exclude-session-id", sys.argv[2]]))
' "$TORTOISE_MODULE" "$LIVE_SESSION_ID" >/dev/null 2>&1 &
  else
    nohup "$PYTHON_BIN" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
sys.path.insert(0, sys.argv[1])
from tortoise.__main__ import main
raise SystemExit(main(["session", "drain"]))
' "$TORTOISE_MODULE" >/dev/null 2>&1 &
  fi
fi
