#!/usr/bin/env bash
# install-local-graph-reaper-schedule.sh — install the scheduled local-graph
# sweep (`tools/reap_local_test_graphs.py --apply`).
#
# WHY THIS EXISTS
# ---------------
# tortoise#4103 / agent-infra#4543: three local FalkorDB containers accumulated
# 2,911 test/eval graphs and two hit maxmemory (OOM), and nothing ran a reaper.
# A reaper that only runs when a human remembers is the tool's docstring with a
# warning sign attached; this installs the missing trigger.
#
# WHY IT IS SAFE TO ARM UNATTENDED — the tool's own gates (not this script's):
#   * dry-run is the default; this schedule is the operator's explicit --apply;
#   * protected names come from config/local-graph-reaper.yml and are checked first;
#   * a graph is residue only when its node count is 0 (content confirms, name
#     only nominates); an unreadable count refuses;
#   * a graph younger than min_age_hours in the observation ledger is never reaped;
#   * BGSAVE must complete with rdb_last_bgsave_status:ok AND advance LASTSAVE,
#     and the RDB must be copied out and verified, or NOTHING is deleted;
#   * every delete goes through graph_delete_guard.safe_graph_delete (#2961).
#
# WHY THE ENTRY POINT IS THE CHECKOUT'S OWN PYTHON, NOT `bash`
# -----------------------------------------------------------
# macOS TCC denies a launchd-spawned `bash` the read of a script under
# ~/Documents; the checkout's own interpreter holds the access (precedent:
# tools/install-graph-write-repair-schedule.sh, agent-infra #427/#431).
#
# Usage:
#   bash tools/install-local-graph-reaper-schedule.sh --apply
#   bash tools/install-local-graph-reaper-schedule.sh --apply --interval 21600
#   bash tools/install-local-graph-reaper-schedule.sh --uninstall --apply
#   bash tools/install-local-graph-reaper-schedule.sh --status
#   bash tools/install-local-graph-reaper-schedule.sh            # render only
#
# Without --apply it renders and reports what it WOULD do, and changes nothing.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.tortoise.local-graph-reaper"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST="$PLIST_DIR/$LABEL.plist"
LOG_DIR="$HOME/.pi/agent/state/local-graph-reaper"
INTERVAL=21600
APPLY=0
UNINSTALL=0
STATUS=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --status) STATUS=1 ;;
    --interval) INTERVAL="${2:?--interval needs a value}"; shift ;;
    -h|--help) sed -n '2,35p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

PY="$REPO/.venv/bin/python"
TOOL="$REPO/tools/reap_local_test_graphs.py"

if [[ "$STATUS" == 1 ]]; then
  echo "label:    $LABEL"
  echo "plist:    $PLIST $([[ -f "$PLIST" ]] && echo '(present)' || echo '(absent)')"
  echo "tool:     $TOOL   $([[ -f "$TOOL" ]] && echo '(present)' || echo '(MISSING)')"
  echo "python:   $PY     $([[ -x "$PY" ]] && echo '(executable)' || echo '(MISSING)')"
  echo "logs:     $LOG_DIR"
  if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
    echo "launchd:  loaded"
    launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -E "state|runs|last exit" | head -5 || true
  else
    echo "launchd:  NOT loaded"
  fi
  echo
  echo "last run log:"
  tail -n 12 "$LOG_DIR/run.log" 2>/dev/null || echo "  (no log yet)"
  exit 0
fi

if [[ "$UNINSTALL" == 1 ]]; then
  if [[ "$APPLY" != 1 ]]; then echo "refusing to uninstall without --apply"; exit 2; fi
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  # Verify the bootout before deleting the plist, or a job still loaded keeps
  # firing every StartInterval with no plist on disk (precedent: the repair job).
  if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
    echo "ERROR: '$LABEL' is STILL LOADED after bootout -- leaving $PLIST in place." >&2
    exit 3
  fi
  rm -f "$PLIST"
  echo "uninstalled $LABEL (verified not loaded)"
  exit 0
fi

if [[ ! -x "$PY" ]]; then echo "ERROR: no executable python at $PY" >&2; exit 2; fi
if [[ ! -f "$TOOL" ]]; then echo "ERROR: no tool at $TOOL" >&2; exit 2; fi

if ! [[ "$INTERVAL" =~ ^[0-9]+$ ]]; then
  echo "ERROR: --interval must be an integer number of seconds (got '$INTERVAL')" >&2
  exit 2
fi
if (( INTERVAL < 30 )); then
  echo "ERROR: --interval must be >= 30s (got ${INTERVAL}s)" >&2
  exit 2
fi

# The worktree guard applies to --apply ONLY: a dry run installs nothing, and
# the plist names this checkout absolutely, so a worktree install would die
# silently when the worktree reaper removes the directory.
if [[ "$APPLY" == 1 && "$REPO" == *"/.worktrees/"* ]]; then
  echo "ERROR: refusing to install from a lane worktree:" >&2
  echo "       $REPO" >&2
  echo "       The job names this path absolutely and the worktree reaper will delete it." >&2
  echo "       Run this from the primary checkout instead." >&2
  exit 2
fi

xml_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

# Carry any container password env set at install time into the plist, so the
# scheduled job does not lose the auth the operator had in their shell. The
# dry-run render redacts the values; --apply writes the plist 0600 via mktemp.
extra_env_entries() {
  local redact="${1:-}"
  local _v _val
  for _v in TORTOISE_TEST_DOCKER_PASSWORD FALKORDB_PASSWORD; do
    if [[ -n "${!_v:-}" ]]; then
      _val="${!_v}"
      [[ "$redact" == "redact" ]] && _val="<REDACTED>"
      printf '    <key>%s</key><string>%s</string>\n' "$_v" "$(xml_escape "$_val")"
    fi
  done
}

render_plist() {
  local redact="${1:-}"
  local extra_env
  extra_env="$(extra_env_entries "$redact")"
  cat <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$(xml_escape "$PY")</string>
    <string>$(xml_escape "$TOOL")</string>
    <string>--apply</string>
  </array>
  <key>WorkingDirectory</key><string>$(xml_escape "$REPO")</string>
  <key>StartInterval</key><integer>$INTERVAL</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$(xml_escape "$LOG_DIR/run.log")</string>
  <key>StandardErrorPath</key><string>$(xml_escape "$LOG_DIR/error.log")</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$(xml_escape "$HOME/.local/bin")</string>
    <key>HOME</key><string>$(xml_escape "$HOME")</string>
${extra_env}
  </dict>
  <key>ProcessType</key><string>Background</string>
</dict>
</plist>
PLIST_EOF
}

echo "label:    $LABEL"
echo "repo:     $REPO"
echo "tool:     $TOOL"
echo "interval: ${INTERVAL}s"
echo "plist:    $PLIST"

if [[ "$APPLY" != 1 ]]; then
  echo
  echo "DRY RUN (no --apply). Rendered plist would be:"
  render_plist redact
  exit 0
fi

mkdir -p "$PLIST_DIR" "$LOG_DIR"
# Render to a temp file, lint, then move into place so a plist that fails lint
# is never left where launchd could try to load it.
tmp="$(mktemp)"
render_plist > "$tmp"
if ! plutil -lint "$tmp" >/dev/null; then
  echo "ERROR: rendered plist is invalid; nothing installed" >&2
  plutil -lint "$tmp" >&2 || true
  rm -f "$tmp"
  exit 1
fi
mv "$tmp" "$PLIST"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl enable "gui/$(id -u)/$LABEL" 2>/dev/null || true

if ! launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  echo "ERROR: '$LABEL' did NOT load after bootstrap -- the sweep would be silently dead." >&2
  exit 3
fi
echo "installed $LABEL (loaded)"
