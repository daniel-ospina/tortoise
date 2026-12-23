#!/usr/bin/env bash
# install-record-reconcile-schedule.sh — install the periodic record↔cache
# reconciliation sweep (issue #9276; the verb itself is #9189 / #9196).
#
# WHY THIS EXISTS (MEASURED, not inferred)
# ----------------------------------------
# `python -m tortoise record-reconcile` compares the Postgres record (truth)
# with the cached FalkorDB graph (cache) and reports divergence as counts
# (§17.2). It landed in #9196 and **nothing scheduled it**: until a timer
# drives it, truth↔cache divergence is observed only when a human remembers to
# type the command. This installs the missing trigger, on the same launchd/cron
# family as the reaper and the queue-reconcile schedules.
#
# WHY THE ENTRY POINT IS THE CHECKOUT'S OWN PYTHON, NOT `bash`
# -----------------------------------------------------------
# macOS TCC is per-binary. A launchd-spawned `bash` is denied the read of a
# script under ~/Documents ("Operation not permitted"), while the checkout's
# own interpreter holds the access (the failure recorded in
# templates/launchd/com.tortoise.worktree-reaper.plist and agent-infra
# #427/#431). The plist starts `<repo>/.venv/bin/python` directly on
# `-m tortoise record-reconcile`.
#
# THE VERB IS READ-ONLY — THE SCHEDULE ADDS NO REPAIR STEP
# --------------------------------------------------------
# The sweep only observes. Its exit codes are the scheduler's signal:
#   * 0 — clean
#   * 3 — divergent (observed)
#   * 2 — NO VERDICT (usage / DSN / unreadable side), never "clean" and never
#         "fix the cron line" — see `_cmd_record_reconcile`'s docstring.
# It logs through `tortoise.record_reconcile` at a verdict-matched severity:
# `verdict=clean` at INFO, `verdict=divergent` at WARNING,
# `verdict=unanswerable` at ERROR. The installed job's stdout/stderr are both
# redirected to the log below, so one scheduled tick appends that line.
#
# CONSTRAINTS CARRIED FROM #9189 (do not re-decide)
# ------------------------------------------------
#   * `--cache-graph` is REQUIRED here and always named EXPLICITLY: the cache
#     graph is `org_<org_id>` or `org_<org_id>_<graph_id>`, not the record's
#     `--graph` scope. The installer refuses to install without it rather than
#     leaving the job to guess.
#   * Both stores are bounded: the cache read by `--timeout-ms` and the record
#     by a connect timeout plus a session `statement_timeout`.
#   * The record DSN is read from the environment (`TORTOISE_RECORD_DSN`),
#     NEVER placed on the command line, and never printed by `--dry-run` or
#     `--status`. The installed plist is created with `mktemp` (0600) and moved
#     into place; the cron line carries the same environment assignment.
#
# USAGE
#   tools/install-record-reconcile-schedule.sh             install (launchd/cron)
#   tools/install-record-reconcile-schedule.sh --dry-run   render; touch nothing
#   tools/install-record-reconcile-schedule.sh --status    show install state
#   tools/install-record-reconcile-schedule.sh --uninstall remove the schedule
#   tools/install-record-reconcile-schedule.sh --help
#
# Required env (or flags):
#   RECORD_RECONCILE_DB / --db                  cache FalkorDB URI (--db)
#   RECORD_RECONCILE_ORG / --org                record org_id (--org)
#   RECORD_RECONCILE_GRAPH / --graph            record graph_id (--graph)
#   RECORD_RECONCILE_CACHE_GRAPH / --cache-graph
#                                               cache graph name (--cache-graph);
#                                               REQUIRED and passed explicitly
#   RECORD_RECONCILE_RECORD_DSN / --record-dsn  Postgres record DSN; falls back
#                                               to TORTOISE_RECORD_DSN. Stored in
#                                               the job environment, never argv.
#
# Optional overrides:
#   TORTOISE_REPO            repo root (default: this script's repo)
#   PYTHON_BIN               interpreter (default: <repo>/.venv/bin/python if
#                            present, else `command -v python3`). Must be >= 3.12.
#   RECORD_RECONCILE_INTERVAL / --interval
#                            interval in SECONDS on BOTH platforms (launchd uses
#                            it directly; cron divides by 60), default 3600.
#   RECORD_RECONCILE_TIMEOUT_MS / --timeout-ms
#                            optional `--timeout-ms` passed to the verb (must be
#                            a positive whole number).
#   AGENTS_DIR               launchd install dir (default $HOME/Library/LaunchAgents).
#                            ⛔ A THROWAWAY $HOME/AGENTS_DIR DOES NOT SANDBOX THIS
#                            SCRIPT. `launchctl` addresses the user domain BY UID
#                            (`gui/$(id -u)`), so a bootstrap here re-points the
#                            LIVE agent launchd holds for that label whatever HOME
#                            says. The install is REFUSED unless AGENTS_DIR is the
#                            LOGIN ACCOUNT's <passwd-home>/Library/LaunchAgents
#                            (resolved from the password database, not the
#                            mutable $HOME) — unless
#                            RECORD_RECONCILE_ALLOW_NONSTANDARD_AGENTS_DIR=1.
#   RECORD_RECONCILE_ALLOW_NONSTANDARD_AGENTS_DIR  set to 1 to permit a
#                            non-standard AGENTS_DIR — at your own risk.
#   RECORD_RECONCILE_ALLOW_WORKTREE  set to 1 to install from a `.worktrees/`
#                            lane checkout (refused by default: the worktree is
#                            reaped when the lane's PR merges).
#   CRONTAB_CMD              crontab binary (default: crontab)
#
# Idempotent: a byte-identical rendered plist skips the reload, and a re-run on
# Linux replaces the prior marker + schedule line rather than accumulating.
#
# ⛔ The INSTALL preflight (required scope, interpreter >= 3.12, tool present,
# psycopg2 importable) runs on the INSTALL / --dry-run path only. `--help`,
# `--status` and `--uninstall` are never gated by it: on the machine where the
# schedule has gone dead — the interpreter moved, a scope variable is unset —
# those are the commands you need.
#
# Exit codes: 0 = ok (or clean skip), 1 = failure (loud), 2 = usage/refusal.
set -uo pipefail

shopt -u patsub_replacement 2>/dev/null || true

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${TORTOISE_REPO:-$(cd "$SCRIPT_DIR/.." && pwd)}"
LABEL="com.tortoise.record-reconcile"
PLIST_NAME="$LABEL.plist"
AGENTS_DIR="${AGENTS_DIR:-$HOME/Library/LaunchAgents}"
PLIST_PATH="$AGENTS_DIR/$PLIST_NAME"
CRONTAB_CMD="${CRONTAB_CMD:-crontab}"
CRON_MARKER="# tortoise-record-reconcile (#9276)"
LOG_PATH="$HOME/.pi/agent/state/record-reconcile.log"

if [ -x "$REPO/.venv/bin/python" ]; then
    PYTHON_BIN="${PYTHON_BIN:-$REPO/.venv/bin/python}"
else
    PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || true)}"
fi

DB="${RECORD_RECONCILE_DB:-}"
ORG="${RECORD_RECONCILE_ORG:-}"
GRAPH="${RECORD_RECONCILE_GRAPH:-}"
CACHE_GRAPH="${RECORD_RECONCILE_CACHE_GRAPH:-}"
RECORD_DSN="${RECORD_RECONCILE_RECORD_DSN:-${TORTOISE_RECORD_DSN:-}}"
if [ -n "${RECORD_RECONCILE_RECORD_DSN:-}" ]; then
    DSN_SURFACE="RECORD_RECONCILE_RECORD_DSN"
else
    DSN_SURFACE="TORTOISE_RECORD_DSN"
fi
INTERVAL="${RECORD_RECONCILE_INTERVAL:-3600}"
TIMEOUT_MS="${RECORD_RECONCILE_TIMEOUT_MS:-}"

# ── fail-closed numeric parsing ────────────────────────────────────────────
# `[ "$X" -lt 1 ]` ERRORS on a value too large for the shell's integer type
# (status 2, which `if` reads as false), so bound the digits BEFORE arithmetic
# and use `! [ "$X" -ge 1 ]` so an overflow/empty value lands in the refusal.
_MAX_DIGITS=9
_require_positive_int() { # $1 = value, $2 = var name
    case "$1" in
        ''|*[!0-9]*)
            echo "ERROR: $2 must be a whole number, got '$1'" >&2
            return 2 ;;
    esac
    if [ "${#1}" -gt "$_MAX_DIGITS" ]; then
        echo "ERROR: $2 out of range (max ${_MAX_DIGITS} digits), got '$1'" >&2
        return 2
    fi
    if ! [ "$1" -ge 1 ] 2>/dev/null; then
        echo "ERROR: $2 must be >= 1, got '$1'" >&2
        return 2
    fi
    return 0
}

validate_interval() {
    _require_positive_int "$INTERVAL" "RECORD_RECONCILE_INTERVAL"
}

# A blank scope value (empty or whitespace-only) is not a scope: the verb
# strips `--cache-graph`, so `' '` would install as an unstated flag.
_is_blank() { [ -z "${1//[[:space:]]/}" ]; }

# cron's minute step is only 0-59, so `*/N` with N >= 60 silently means hourly;
# render whole-hour intervals in the hour field and warn when cron cannot
# express the interval exactly (minutes must divide 60, hours must divide 24).
cron_schedule_field() {
    local interval="$INTERVAL" minutes hours
    minutes=$(( 10#$interval / 60 ))
    [ "$minutes" -lt 1 ] && minutes=1
    if [ $(( 10#$interval % 60 )) -ne 0 ]; then
        echo "WARNING: cron takes RECORD_RECONCILE_INTERVAL in whole minutes; ${interval}s floors to ${minutes} min" >&2
    fi
    if [ "$minutes" -lt 60 ]; then
        if [ $(( 60 % minutes )) -ne 0 ]; then
            echo "WARNING: cron minute field cannot express every ${minutes} min evenly; */${minutes} fires at the minutes it names (max gap ${minutes} min)" >&2
        fi
        printf '*/%s * * * *' "$minutes"
        return 0
    fi
    if [ $(( minutes % 60 )) -ne 0 ]; then
        echo "WARNING: cron cannot express RECORD_RECONCILE_INTERVAL ${interval}s exactly (${minutes} min is not whole hours); scheduling hourly at minute 0" >&2
        printf '0 * * * *'
        return 0
    fi
    hours=$(( minutes / 60 ))
    if [ "$hours" -eq 24 ]; then
        printf '0 0 * * *'
    elif [ "$hours" -lt 24 ] && [ $(( 24 % hours )) -eq 0 ]; then
        if [ "$hours" -eq 1 ]; then
            printf '0 * * * *'
        else
            printf '0 */%s * * *' "$hours"
        fi
    elif [ "$hours" -lt 24 ]; then
        echo "WARNING: cron hour field cannot express every ${hours}h evenly (${interval}s); scheduling hourly at minute 0" >&2
        printf '0 * * * *'
    else
        echo "WARNING: cron cannot express RECORD_RECONCILE_INTERVAL ${interval}s (${minutes} min); scheduling daily at 00:00" >&2
        printf '0 0 * * *'
    fi
}

usage() {
    sed -n '2,/^# Exit codes:/p' "$0" | sed 's/^# \{0,1\}//'
}

# ── escaping / quoting ─────────────────────────────────────────────────────
_xml_escape() {
    local s="$1"
    s="${s//&/&amp;}"
    s="${s//</&lt;}"
    s="${s//>/&gt;}"
    printf '%s' "$s"
}

# Quote ONE value for the crontab line: cron parses `%` before `/bin/sh -c`,
# so `%` is backslash-escaped on the raw value, then the result is
# single-quoted (embedded `'` becomes `'\''`).
_cron_word() {
    printf "'%s'" "$(printf '%s' "${1//%/\\%}" | sed "s/'/'\\\\''/g")"
}

# Mask the record DSN inside rendered/read-back cron lines: each carries
# `TORTOISE_RECORD_DSN=...`, and `--status` reads it back from the crontab —
# the header promises the secret is never printed. Walk the lines as shell
# words with a quote state that persists across lines (a legacy value carrying
# a newline splits its quoted word): a token inside an operator-controlled
# quoted value is never mistaken for the assignment, only the DSN's quoted
# word is replaced so the interpreter after it stays visible, and the walk
# continues across a split value until its quote closes, and only ever treats
# a marker's job block as ours when the line after the marker looks like the
# job (a legacy fragment carries the assignment; orphaned markers do not).
# Modes:
#   _redact_cron_dsn                     mask every input line
#   _redact_cron_dsn MARKER              print MARKER + its masked job lines
#   _redact_cron_dsn --drop MARKER       print every line EXCEPT MARKER's job
_redact_cron_dsn() {
    local mode="print"
    if [ "${1:-}" = "--drop" ]; then mode="drop"; shift; fi
    awk -v marker="${1:-}" -v mode="$mode" '
        BEGIN { inq = 0; masking = 0; waiting = 0; job = 0 }
        function job_shape(line) {
            return index(line, "TORTOISE_RECORD_DSN=") > 0 || index(line, "record-reconcile") > 0
        }
        function mask_line(line,   n, i, c, out, w, sp) {
            n = length(line); out = ""; i = 1
            while (i <= n) {
                c = substr(line, i, 1)
                if (masking == 1) {
                    if (c == "\047") {
                        if (substr(line, i, 4) == "\047\\\047\047") { i += 4; continue }
                        masking = 0
                    }
                    i++
                    continue
                }
                if (inq == 1) {
                    out = out c
                    if (c == "\047") {
                        if (substr(line, i, 4) == "\047\\\047\047") {
                            out = out substr(line, i + 1, 3)
                            i += 4
                            continue
                        }
                        inq = 0
                    }
                    i++
                    continue
                }
                if (c == "\047") { inq = 1; out = out c; i++; continue }
                if ((i == 1 || substr(line, i - 1, 1) == " ") && substr(line, i, 20) == "TORTOISE_RECORD_DSN=") {
                    w = i + 20
                    out = out substr(line, i, 20) "\047<REDACTED>\047"
                    if (substr(line, w, 1) == "\047") {
                        masking = 1
                        i = w + 1
                        continue
                    }
                    sp = index(substr(line, w), " ")
                    i = (sp > 0) ? w + sp - 1 : n + 1
                    continue
                }
                out = out c
                i++
            }
            return out
        }
        {
            if (mode == "drop") {
                if (waiting == 1) {
                    waiting = 0
                    if (job_shape($0)) {
                        masking = 0; inq = 0
                        mask_line($0)
                        job = 1
                        if (masking == 0 && inq == 0) job = 0
                        next
                    }
                    print
                    next
                }
                if (job == 1) {
                    mask_line($0)
                    if (masking == 0 && inq == 0) job = 0
                    next
                }
                if ($0 == marker) { waiting = 1; next }
                print
                next
            }
            if (marker != "") {
                if (waiting == 1) {
                    waiting = 0
                    if (job_shape($0)) {
                        masking = 0; inq = 0
                        out = mask_line($0)
                        if (out != "") print out
                        job = 1
                        if (masking == 0 && inq == 0) job = 0
                    }
                    next
                }
                if (job == 1) {
                    out = mask_line($0)
                    if (out != "") print out
                    if (masking == 0 && inq == 0) job = 0
                    next
                }
                if ($0 == marker) { print; waiting = 1 }
                next
            }
            out = mask_line($0)
            if (out != "") print out
            inq = 0; masking = 0
        }'
}

# ── the login account's home (launchctl acts on gui/<uid>, not $HOME) ──────
_login_home() {
    local user
    user="$(id -un)"
    if command -v getent >/dev/null 2>&1; then
        getent passwd "$user" 2>/dev/null | cut -d: -f6
    elif command -v dscl >/dev/null 2>&1; then
        dscl . -read "/Users/$user" NFSHomeDirectory 2>/dev/null \
            | awk '{print $2}'
    else
        eval echo "~$user"
    fi
}

require_standard_agents_dir() {
    local expected
    expected="$(_login_home)/Library/LaunchAgents"
    [ "$AGENTS_DIR" = "$expected" ] && return 0
    if [ "${RECORD_RECONCILE_ALLOW_NONSTANDARD_AGENTS_DIR:-0}" = "1" ]; then
        echo "WARNING: AGENTS_DIR '$AGENTS_DIR' is not the login account's '$expected'; launchctl acts on gui/$(id -u)/$LABEL regardless (RECORD_RECONCILE_ALLOW_NONSTANDARD_AGENTS_DIR=1)" >&2
        return 0
    fi
    echo "ERROR: refusing to install/uninstall to non-standard AGENTS_DIR '$AGENTS_DIR'." >&2
    echo "  launchctl addresses the user domain BY UID, so a throwaway HOME/AGENTS_DIR" >&2
    echo "  does NOT sandbox this install — it would re-point the LIVE" >&2
    echo "  gui/$(id -u)/$LABEL agent (login account dir: '$expected')." >&2
    echo "  Set RECORD_RECONCILE_ALLOW_NONSTANDARD_AGENTS_DIR=1 to override." >&2
    return 2
}

# ── install preflight: never install a job that can only fail ──────────────
install_preflight() {
    if _is_blank "$DB"; then
        echo "ERROR: refusing to install: RECORD_RECONCILE_DB (or --db) is required." >&2
        return 2
    fi
    if _is_blank "$ORG"; then
        echo "ERROR: refusing to install: RECORD_RECONCILE_ORG (or --org) is required." >&2
        return 2
    fi
    if _is_blank "$GRAPH"; then
        echo "ERROR: refusing to install: RECORD_RECONCILE_GRAPH (or --graph) is required." >&2
        return 2
    fi
    if _is_blank "$CACHE_GRAPH"; then
        echo "ERROR: refusing to install: RECORD_RECONCILE_CACHE_GRAPH (or --cache-graph) is required." >&2
        echo "       The cache graph is org_<org_id> or org_<org_id>_<graph_id>, not the" >&2
        echo "       record's --graph scope; the installer always names it explicitly." >&2
        return 2
    fi
    if [ -z "$RECORD_DSN" ]; then
        echo "ERROR: refusing to install: no record DSN." >&2
        echo "       Pass --record-dsn or set RECORD_RECONCILE_RECORD_DSN (or" >&2
        echo "       TORTOISE_RECORD_DSN). Without it the job exits 2 on every fire." >&2
        return 2
    fi
    validate_interval || return $?
    if [ -n "$TIMEOUT_MS" ]; then
        _require_positive_int "$TIMEOUT_MS" "RECORD_RECONCILE_TIMEOUT_MS" || return $?
    fi
    if [ "${RECORD_RECONCILE_ALLOW_WORKTREE:-0}" != "1" ]; then
        case "$REPO" in
            */.worktrees/*)
                echo "ERROR: refusing to install from a lane worktree:" >&2
                echo "       $REPO" >&2
                echo "       The job names this path absolutely and the worktree is reaped" >&2
                echo "       when its PR merges. Install from the main checkout, or set" >&2
                echo "       RECORD_RECONCILE_ALLOW_WORKTREE=1 for a short-lived experiment." >&2
                return 2 ;;
        esac
    fi
    if [ -z "${PYTHON_BIN:-}" ] || [ ! -x "$PYTHON_BIN" ]; then
        echo "ERROR: no usable interpreter (looked for $REPO/.venv/bin/python and python3)." >&2
        echo "       tortoise requires Python >= 3.12; set PYTHON_BIN to one." >&2
        return 2
    fi
    if ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
        echo "ERROR: refusing to install: $PYTHON_BIN is older than 3.12." >&2
        return 2
    fi
    if [ ! -f "$REPO/tortoise/__main__.py" ]; then
        echo "ERROR: refusing to install: $REPO/tortoise/__main__.py not found." >&2
        return 2
    fi
    if [ ! -f "$REPO/tortoise/record_reconcile.py" ]; then
        echo "ERROR: refusing to install: $REPO/tortoise/record_reconcile.py not found." >&2
        return 2
    fi
    if ! "$PYTHON_BIN" -c 'import psycopg2' 2>/dev/null; then
        echo "ERROR: refusing to install: '$PYTHON_BIN' cannot import psycopg2." >&2
        echo "       record-reconcile would exit 2 on every fire; install the postgres extra." >&2
        return 2
    fi
    # A non-empty DSN is not a USABLE one: `record_dsn` (the module the verb
    # itself calls) refuses a non-Postgres scheme, whitespace, and a hostless
    # URI, so a bad value installs a job that exits 2 on every fire. Probe with
    # the module that OWNS the rule; the value travels in the probe's own
    # environment, never in argv.
    local dsn_probe
    if ! dsn_probe="$(
            cd "$REPO" && _RR_DSN_PROBE="$RECORD_DSN" _RR_DSN_SURFACE="$DSN_SURFACE" "$PYTHON_BIN" -c '
import os, sys
from tortoise.record_writer import record_dsn
try:
    raw = os.environ.get("_RR_DSN_PROBE", "")
    if record_dsn(raw, surface=os.environ.get("_RR_DSN_SURFACE") or None) is None:
        raise ValueError("the record DSN is blank")
    if raw != raw.strip():
        raise ValueError("the record DSN has leading or trailing whitespace")
except Exception as exc:
    print(exc, file=sys.stderr)
    raise SystemExit(1)
' 2>&1
        )"; then
        echo "ERROR: refusing to install: the record DSN is not usable." >&2
        [ -n "$dsn_probe" ] && printf '%s\n' "$dsn_probe" | sed 's/^/       /' >&2
        return 2
    fi
    JOB_PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    return 0
}

# ── rendering ─────────────────────────────────────────────────────────────
# QUOTED heredoc + literal placeholder expansion: an unquoted heredoc would run
# command substitution on any backtick in the prose (the #7810 queue-reconcile
# finding), and bash 5.2 `patsub_replacement` would corrupt `&amp;` escapes.
_plist_template() {
    cat <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>@@LABEL@@</string>
  <!-- Entry point is the CHECKOUT'S OWN interpreter, not bash: macOS TCC is
       per-binary and denies a launchd-spawned bash the read of a script under
       ~/Documents, while this interpreter holds the access (see the header). -->
  <key>ProgramArguments</key>
  <array>
    <string>@@PYTHON_BIN@@</string>
    <string>-m</string>
    <string>tortoise</string>
    <string>record-reconcile</string>
    <string>--db</string>
    <string>@@DB@@</string>
    <string>--org</string>
    <string>@@ORG@@</string>
    <string>--graph</string>
    <string>@@GRAPH@@</string>
    <string>--cache-graph</string>
    <string>@@CACHE_GRAPH@@</string>
@@TIMEOUT_ARGS@@
  </array>
  <key>WorkingDirectory</key><string>@@REPO@@</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key><string>@@HOME@@</string>
    <key>PATH</key><string>@@JOB_PATH@@</string>
    <!-- The record DSN lives in the environment, never in argv. The plist is
         written from mktemp (0600) so the secret is not world-readable. -->
    <key>TORTOISE_RECORD_DSN</key><string>@@DSN@@</string>
  </dict>
  <key>StartInterval</key><integer>@@INTERVAL@@</integer>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>@@LOG_PATH@@</string>
  <key>StandardErrorPath</key><string>@@LOG_PATH@@</string>
</dict>
</plist>
PLIST
}

render_plist() {
    local redact="${1:-}"
    local dsn="$RECORD_DSN"
    [ "$redact" = "redact" ] && dsn="<REDACTED>"
    local timeout_args=""
    if [ -n "$TIMEOUT_MS" ]; then
        timeout_args="    <string>--timeout-ms</string>
    <string>$TIMEOUT_MS</string>"
    fi
    local out
    out="$(_plist_template)"
    out="${out//@@LABEL@@/$(_xml_escape "$LABEL")}"
    out="${out//@@PYTHON_BIN@@/$(_xml_escape "$PYTHON_BIN")}"
    out="${out//@@DB@@/$(_xml_escape "$DB")}"
    out="${out//@@ORG@@/$(_xml_escape "$ORG")}"
    out="${out//@@GRAPH@@/$(_xml_escape "$GRAPH")}"
    out="${out//@@CACHE_GRAPH@@/$(_xml_escape "$CACHE_GRAPH")}"
    out="${out//@@TIMEOUT_ARGS@@/$timeout_args}"
    out="${out//@@REPO@@/$(_xml_escape "$REPO")}"
    out="${out//@@HOME@@/$(_xml_escape "$HOME")}"
    out="${out//@@JOB_PATH@@/$(_xml_escape "$JOB_PATH")}"
    out="${out//@@DSN@@/$(_xml_escape "$dsn")}"
    out="${out//@@INTERVAL@@/$INTERVAL}"
    out="${out//@@LOG_PATH@@/$(_xml_escape "$LOG_PATH")}"
    printf '%s\n' "$out"
}

cron_command() {
    local redact="${1:-}"
    local dsn="$RECORD_DSN"
    [ "$redact" = "redact" ] && dsn="<REDACTED>"
    local timeout_arg=""
    if [ -n "$TIMEOUT_MS" ]; then
        timeout_arg=" --timeout-ms $(_cron_word "$TIMEOUT_MS")"
    fi
    printf 'cd %s && PATH=%s HOME=%s TORTOISE_RECORD_DSN=%s %s -m tortoise record-reconcile --db %s --org %s --graph %s --cache-graph %s%s >> %s 2>&1' \
        "$(_cron_word "$REPO")" \
        "$(_cron_word "$JOB_PATH")" \
        "$(_cron_word "$HOME")" \
        "$(_cron_word "$dsn")" \
        "$(_cron_word "$PYTHON_BIN")" \
        "$(_cron_word "$DB")" \
        "$(_cron_word "$ORG")" \
        "$(_cron_word "$GRAPH")" \
        "$(_cron_word "$CACHE_GRAPH")" \
        "$timeout_arg" \
        "$(_cron_word "$LOG_PATH")"
}

cron_line() {
    echo "$CRON_MARKER"
    echo "$(cron_schedule_field) $(cron_command "${1:-}")"
}

job_loaded() {
    launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1
}

# ── reading back the installed plist (never print the secret) ──────────────
_plist_unescape() {
    local s="$1"
    s="${s//&lt;/<}"
    s="${s//&gt;/>}"
    s="${s//&amp;/&}"
    printf '%s' "$s"
}

_plist_program_args() {
    awk '
        /<key>ProgramArguments<\/key>/ { inarr = 1; next }
        inarr && /<\/array>/ { inarr = 0 }
        inarr {
            line = $0
            sub(/^[[:space:]]*<string>/, "", line)
            sub(/<\/string>[[:space:]]*$/, "", line)
            if (line != $0) print line
        }
    ' "$1"
}

_plist_integer() {
    awk -v key="$2" '
        index($0, "<key>" key "</key>") {
            line = $0
            sub(/.*<integer>/, "", line)
            sub(/<\/integer>.*/, "", line)
            if (line != $0) { print line; exit }
        }
    ' "$1"
}

install_darwin() {
    require_standard_agents_dir || return $?
    install_preflight || return $?
    if [ "$PLAN_ONLY" = 1 ]; then
        render_plist redact
        echo "# DRY RUN — nothing written, nothing loaded. Target would be: $PLIST_PATH" >&2
        return 0
    fi
    mkdir -p "$AGENTS_DIR" "$(dirname "$LOG_PATH")" || {
        echo "ERROR: cannot create '$AGENTS_DIR' or '$(dirname "$LOG_PATH")'." >&2
        echo "       launchd opens StandardOutPath before exec; without it the job cannot run." >&2
        return 1
    }
    local tmp
    tmp="$(mktemp)" || return 1
    render_plist > "$tmp"
    local changed=1
    if [ -f "$PLIST_PATH" ] && cmp -s "$PLIST_PATH" "$tmp"; then
        changed=0
    fi
    mv "$tmp" "$PLIST_PATH"
    if [ "$changed" -eq 0 ]; then
        if job_loaded; then
            echo "unchanged: $PLIST_PATH (loaded; no reload)"
        else
            launchctl enable "gui/$(id -u)/$LABEL" 2>/dev/null || true
            if ! launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"; then
                echo "ERROR: launchctl bootstrap failed — see 'launchctl print gui/$(id -u)/$LABEL'" >&2
                return 1
            fi
            echo "unchanged: $PLIST_PATH (was NOT loaded — bootstrapped now)"
        fi
    else
        launchctl bootout "gui/$(id -u)" "$PLIST_PATH" 2>/dev/null || true
        launchctl enable "gui/$(id -u)/$LABEL" 2>/dev/null || true
        if ! launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"; then
            echo "ERROR: launchctl bootstrap failed — see 'launchctl print gui/$(id -u)/$LABEL'" >&2
            return 1
        fi
        echo "installed + loaded: $PLIST_PATH (interval ${INTERVAL}s)"
    fi
    plutil -lint "$PLIST_PATH" >/dev/null 2>&1 \
        || { echo "ERROR: rendered plist is invalid" >&2; return 1; }
    return 0
}

install_linux() {
    install_preflight || return $?
    if [ "$PLAN_ONLY" = 1 ]; then
        cron_line redact
        echo "# DRY RUN — nothing written, no crontab change." >&2
        return 0
    fi
    mkdir -p "$(dirname "$LOG_PATH")" || {
        echo "ERROR: cannot create log directory '$(dirname "$LOG_PATH")'." >&2
        echo "       cron's shell fails the log redirect without it, so the job cannot run." >&2
        return 1
    }
    local current new_line filtered
    current="$($CRONTAB_CMD -l 2>/dev/null || true)"
    new_line="$(cron_line | tail -1)"
    filtered="$(printf '%s\n' "$current" | _redact_cron_dsn --drop "$CRON_MARKER")"
    if [ -n "$filtered" ]; then
        printf '%s\n%s\n%s\n' "$filtered" "$CRON_MARKER" "$new_line" \
            | $CRONTAB_CMD - || return 1
    else
        printf '%s\n%s\n' "$CRON_MARKER" "$new_line" | $CRONTAB_CMD - || return 1
    fi
    local shown
    shown="$(printf '%s\n' "$new_line" | _redact_cron_dsn)"
    if grep -qF "$CRON_MARKER" <<<"$current"; then
        echo "updated cron entry: $shown"
    else
        echo "installed cron entry: $shown"
    fi
    return 0
}

status() {
    echo "=== $LABEL ==="
    echo "configured (from THIS shell's environment — not necessarily installed):"
    echo "  repo       : $REPO"
    echo "  interval   : ${INTERVAL}s"
    echo "  log        : $LOG_PATH"
    if [ -n "$RECORD_DSN" ]; then
        echo "  record dsn : <set>"
    else
        echo "  record dsn : <unset>"
    fi
    case "$(uname -s)" in
        Darwin)
            if [ -f "$PLIST_PATH" ]; then
                local args iv
                args="$(_plist_program_args "$PLIST_PATH")"
                echo "installed  : $PLIST_PATH"
                echo "installed job (read FROM the plist — what launchd will run):"
                echo "  command    : $(_plist_unescape "$(printf '%s\n' "$args" | tr '\n' ' ')")"
                iv="$(_plist_integer "$PLIST_PATH" StartInterval)"
                echo "  interval   : ${iv}s"
                plutil -lint "$PLIST_PATH" >/dev/null 2>&1 && echo "  plist lint : OK"
                if job_loaded; then
                    echo "  loaded     : yes"
                else
                    echo "  loaded     : NO — run this script with no arguments to load it"
                fi
            else
                echo "installed  : NOT installed ($PLIST_PATH missing)"
            fi
            ;;
        Linux)
            if { $CRONTAB_CMD -l 2>/dev/null || true; } | grep -qF "$CRON_MARKER"; then
                echo "installed  : cron entry present (this IS the job — read it, DSN masked):"
                { $CRONTAB_CMD -l 2>/dev/null || true; } | _redact_cron_dsn "$CRON_MARKER"
            else
                echo "installed  : NOT installed (no $CRON_MARKER in crontab)"
            fi
            ;;
        *) echo "unsupported platform: $(uname -s)"; return 1 ;;
    esac
    return 0
}

uninstall() {
    case "$(uname -s)" in
        Darwin)
            require_standard_agents_dir || return $?
            launchctl bootout "gui/$(id -u)" "$PLIST_PATH" 2>/dev/null || true
            rm -f "$PLIST_PATH"
            echo "removed $PLIST_PATH"
            ;;
        Linux)
            local current filtered
            current="$($CRONTAB_CMD -l 2>/dev/null || true)"
            filtered="$(printf '%s\n' "$current" | _redact_cron_dsn --drop "$CRON_MARKER")"
            if [ -n "$filtered" ]; then
                printf '%s\n' "$filtered" | $CRONTAB_CMD - || return 1
            else
                printf '' | $CRONTAB_CMD - || return 1
            fi
            echo "removed cron entry ($CRON_MARKER)"
            ;;
        *) echo "unsupported platform: $(uname -s)" >&2; return 1 ;;
    esac
    return 0
}

# ── argument parsing (two passes: validate all, then act) ──────────────────
PLAN_ONLY=0
ACTION=""
ARGS=("$@")
_i=0
while [ "$_i" -lt "${#ARGS[@]}" ]; do
    _arg="${ARGS[$_i]}"
    case "$_arg" in
        --dry-run) PLAN_ONLY=1 ;;
        --status) ACTION="status" ;;
        --uninstall) ACTION="uninstall" ;;
        --help|-h) ACTION="help" ;;
        --db) _i=$((_i+1)); [ "$_i" -lt "${#ARGS[@]}" ] || { echo "ERROR: --db needs a value" >&2; exit 2; }; DB="${ARGS[$_i]}" ;;
        --db=*) DB="${_arg#--db=}" ;;
        --org) _i=$((_i+1)); [ "$_i" -lt "${#ARGS[@]}" ] || { echo "ERROR: --org needs a value" >&2; exit 2; }; ORG="${ARGS[$_i]}" ;;
        --org=*) ORG="${_arg#--org=}" ;;
        --graph) _i=$((_i+1)); [ "$_i" -lt "${#ARGS[@]}" ] || { echo "ERROR: --graph needs a value" >&2; exit 2; }; GRAPH="${ARGS[$_i]}" ;;
        --graph=*) GRAPH="${_arg#--graph=}" ;;
        --cache-graph) _i=$((_i+1)); [ "$_i" -lt "${#ARGS[@]}" ] || { echo "ERROR: --cache-graph needs a value" >&2; exit 2; }; CACHE_GRAPH="${ARGS[$_i]}" ;;
        --cache-graph=*) CACHE_GRAPH="${_arg#--cache-graph=}" ;;
        --record-dsn) _i=$((_i+1)); [ "$_i" -lt "${#ARGS[@]}" ] || { echo "ERROR: --record-dsn needs a value" >&2; exit 2; }; RECORD_DSN="${ARGS[$_i]}"; DSN_SURFACE="--record-dsn" ;;
        --record-dsn=*) RECORD_DSN="${_arg#--record-dsn=}"; DSN_SURFACE="--record-dsn" ;;
        --interval) _i=$((_i+1)); [ "$_i" -lt "${#ARGS[@]}" ] || { echo "ERROR: --interval needs a value" >&2; exit 2; }; INTERVAL="${ARGS[$_i]}" ;;
        --interval=*) INTERVAL="${_arg#--interval=}" ;;
        --timeout-ms) _i=$((_i+1)); [ "$_i" -lt "${#ARGS[@]}" ] || { echo "ERROR: --timeout-ms needs a value" >&2; exit 2; }; TIMEOUT_MS="${ARGS[$_i]}" ;;
        --timeout-ms=*) TIMEOUT_MS="${_arg#--timeout-ms=}" ;;
        *) echo "ERROR: unknown argument: $_arg (use --dry-run, --status, --uninstall, --help, or nothing)" >&2
           usage >&2; exit 2 ;;
    esac
    _i=$((_i+1))
done

case "$ACTION" in
    help) usage; exit 0 ;;
    status) status; exit $? ;;
    uninstall)
        if [ "$PLAN_ONLY" = 1 ]; then
            echo "ERROR: --dry-run and --uninstall are mutually exclusive (--dry-run" >&2
            echo "       promises no side effects; --uninstall removes the schedule)." >&2
            exit 2
        fi
        uninstall; exit $?
        ;;
esac

case "$(uname -s)" in
    Darwin) install_darwin || exit $? ;;
    Linux) install_linux || exit $? ;;
    *) echo "ERROR: unsupported platform: $(uname -s) (launchd/cron only)" >&2; exit 1 ;;
esac
if [ "$PLAN_ONLY" = 1 ]; then
    exit 0
fi
echo "record-reconcile schedule installed (interval ${INTERVAL}s)."
echo "Verify: $0 --status"
echo "Logs:   $LOG_PATH"
