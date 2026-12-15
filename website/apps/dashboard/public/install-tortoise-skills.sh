#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Premise Labs
#
# ── Licence: MIT (in-band, not a served sidecar) ───────────────────────────
# This installer is part of the Tortoise CONSUMER surface and is licensed under
# MIT — it does NOT inherit the repository's BSL, which governs the engine.
#
# The notice is reproduced INSIDE this file on purpose. A `curl … | bash` user
# receives this script's bytes and nothing else: a licence file served next to
# the script (or next to the skills) never travels with a piped download, so
# MIT's "included in all copies" condition can only be met for a single-file
# script by carrying the notice in the file itself. (Contrast #526's client
# dist, where client/LICENSE ships INSIDE the wheel — the notice is packaged
# with the artifact.) The same MIT text is served beside the skills at
# https://app.premiselabs.co/skills/LICENSE.
#
# MIT License
#
# Copyright (c) 2026 Premise Labs
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
# ───────────────────────────────────────────────────────────────────────────
# install-tortoise-skills.sh — install the official Tortoise agent skills.
#
# The skills are downloaded from the Tortoise product site
# (https://app.premiselabs.co/skills/<name>/SKILL.md) — no git clone, no
# third-party repo.
#
# ── WHICH REPO AUTHORS WHAT (#4643) ────────────────────────────────────────
# Two repos hold Tortoise consumer artifacts, and editing the wrong one is a
# drift rather than a fork. This header is the statement a contributor reads:
#
#   * The three reusable skills this script installs are AUTHORED in the public
#     MIT repo https://github.com/daniel-ospina/tortoise-skills-and-integrations.
#     The copies served here are a DERIVED MIRROR: they are pinned in
#     `config/served-skills-upstream.yml` and gated fail-closed by
#     `tools/served_skills_parity.py`: the offline served↔pin check runs per-PR,
#     and the upstream (honesty/currency/scope) arm runs before the dashboard
#     deploy and daily on a schedule. `--sync` re-derives. To change one of those
#     skills, edit it UPSTREAM and re-derive — never edit a served copy here.
#   * THIS script and the onboarding instructions are authored HERE, in
#     https://github.com/daniel-ospina/tortoise — the script at
#     `website/apps/dashboard/public/install-tortoise-skills.sh` (its source of
#     truth was moved out of the MIT repo by #3324 because that copy went
#     stale) and the onboarding document at `tortoise/onboarding/SKILL.md`
#     (served, but not installed by this script since #4365).
#
# The ownership rationale and the artifacts NOT covered by the pin:
# `docs/license-notes.md` §7.
#
# Project-scoped for Claude Code / Codex / Cursor (installs into the current
# project's skills dir — version-controllable, non-destructive to the
# machine); personal for Pi (~/.pi/agent/skills — the only supported path).
#
# Usage:
#   curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness claude
#   (or codex | cursor | pi | hermes | antigravity)
#
# Idempotent: re-running updates the skills in place and refreshes the version
# stamp. A destination that already holds a file we did not write is backed up
# once and then MERGED — our payload becomes the file, foreign frontmatter keys
# and the foreign banner/trailer blocks are preserved, never silently dropped
# (#4327). Prints the verify step.
set -euo pipefail

SKILLS_VERSION="v3"   # bump when the skill set changes
SKILLS_BASE="https://app.premiselabs.co/skills"
# v3 (#4365): -tortoise-onboarding. Onboarding is a one-time SETUP FLOW, not a
# reusable capability, so it is NOT installed into a harness's skills
# namespace — it is DELIVERED as instructions (the served document at
# $SKILLS_BASE/tortoise-onboarding/SKILL.md, also printed by `tortoise init`)
# plus the per-harness MCP config the dashboard's universal command writes.
# This installer ships the three reusable capabilities only. v2 (#1998 W2) had
# added the 4th; it is also the one basename with no upstream counterpart, so
# it widened a flat, shared namespace this installer only MERGES into (#4327).
SKILLS=(how-to-use-tortoise tortoise-decide tortoise-file-finding)

usage() {
  cat <<'HELP'
Usage: install-tortoise-skills.sh --harness claude|codex|cursor|pi|hermes|antigravity

Installs the official Tortoise skills into the harness's skills directory:
  claude -> .claude/skills    (project)
  codex  -> .agents/skills    (project)  — Codex's documented skill root (#2329);
                                       (Codex also scans ~/.agents/skills — this
                                       installer writes the project root only)
  cursor -> .cursor/skills   (project)
  pi     -> ~/.pi/agent/skills (personal)
  hermes -> $HERMES_HOME/skills (personal; default ~/.hermes/skills — the
            agent's "primary directory and source of truth", docs
            user-guide/features/skills)
  antigravity -> .agents/skills (project) — Antigravity's documented default
            skill root (docs antigravity.google/docs/skills: "Antigravity
            defaults to .agents/skills"), the same path Codex reads

Run: curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness <harness>
HELP
  exit 0
}

HARNESS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --harness) [ $# -ge 2 ] || { echo "Missing value for --harness" >&2; exit 2; }
               HARNESS="${2}"; shift 2 ;;
    -h|--help) usage ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$HARNESS" ]; then
  echo "Usage: install-tortoise-skills.sh --harness claude|codex|cursor|pi|hermes|antigravity" >&2
  exit 2
fi

# #15545: Hermes' skill root, resolved the way every Python resolver does —
# $HERMES_HOME else ~/.hermes, with a tilde EXPANDED and a RELATIVE value
# anchored at $HOME (`hermes_config.hermes_home`, and the #3818 CODEX_HOME
# rule). ⛔ The anchor is load-bearing: `HERMES_HOME=relhermes` used to install
# into `./relhermes/skills` under the user's PROJECT, which Hermes never reads
# (it resolves `$HOME/relhermes/…`), and `HERMES_HOME=~/custom` created a
# literal `~` directory in the cwd. Kept as a function so the `case` arm stays
# one line — `harnesses.test.js` READS the arms to prove every harness a prompt
# sends here is accepted.
hermes_skills_root() {
  hh="${HERMES_HOME:-$HOME/.hermes}"
  case "$hh" in
    "~") hh="$HOME" ;;
    "~/"*) hh="$HOME/${hh#\~/}" ;;
    /*) ;;
    *) hh="$HOME/$hh" ;;
  esac
  printf '%s' "$hh"
}

case "$HARNESS" in
  claude) DEST=".claude/skills" ;;
  codex)  DEST=".agents/skills" ;;
  cursor) DEST=".cursor/skills" ;;
  pi)     DEST="$HOME/.pi/agent/skills" ;;
  # Hermes keeps its state tree under $HERMES_HOME and reads skills from
  # <that>/skills — "the primary directory and source of truth" (docs
  # user-guide/features/skills). `hermes_skills_root` owns the resolution.
  hermes) DEST="$(hermes_skills_root)/skills" ;;
  # #15607: Antigravity's default skill root is `.agents/skills` in the
  # workspace (its docs: "Antigravity defaults to .agents/skills, but still
  # maintains backward compatibility for .agent/skills"). The PERSONAL root is
  # ~/.gemini/config/skills, which this installer deliberately does not write:
  # like the Codex arm above, it writes the project root only.
  antigravity) DEST=".agents/skills" ;;
  *) echo "Unknown harness: $HARNESS (expected claude|codex|cursor|pi|hermes|antigravity)" >&2; exit 2 ;;
esac

echo "Installing Tortoise skills (${SKILLS_VERSION}) into: $DEST"
mkdir -p "$DEST"

# Version stamp (#3): record the installed version in a SIDECAR, never in the
# skill bodies — the served SKILL.md files must stay byte-identical to their
# originals (the `^name:` payload check below and the canonical<->mirror parity
# test both depend on that). Read any previous stamp first so a re-run can
# report an upgrade and flag an on-disk copy that drifted.
STAMP="$DEST/.tortoise-skills-version"
prev_version=""
if [ -f "$STAMP" ]; then
  # `awk ... exit` (not `sed | head`) — reading an advisory file must never
  # abort the install under `set -euo pipefail`, and an unreadable stamp is
  # not fatal.
  prev_version="$(awk -F= '/^skills_version=/{print $2; exit}' "$STAMP" 2>/dev/null || true)"
fi

# Cross-platform digest (macOS ships shasum, GNU userland ships sha256sum).
# Empty when neither exists — the stamp then records the version only, rather
# than advertising content identity it cannot compute.
if command -v sha256sum >/dev/null 2>&1; then SHA_TOOL="sha256sum"
elif command -v shasum >/dev/null 2>&1; then SHA_TOOL="shasum"
else SHA_TOOL=""; fi

sha256_of() {
  case "$SHA_TOOL" in
    sha256sum) sha256sum "$1" | cut -d' ' -f1 ;;
    shasum)    shasum -a 256 "$1" | cut -d' ' -f1 ;;
    *)         return 1 ;;
  esac
}

# ── Recoverable delivery (#16312) ─────────────────────────────────────────
# Prepare the complete set before replacing anything, keep the real previous
# files and the latest locally edited copies under the user's HOME, and finish
# or undo an interrupted change before downloading again. The reservation and
# pending identifier live by the destination as one opaque file (the shared
# .agents/skills root is coordinated by its physical path, not by harness name).
RECOVERY_ROOT="$HOME/.tortoise/skill-recovery"
PENDING_MARKER="$DEST/.tortoise-skills.pending"
HOST_NAME="$(hostname 2>/dev/null || uname -n 2>/dev/null || echo unknown)"
PENDING_ACTIVE=0
LOCK_ACQUIRED=0
LOCK_TOKEN=""
REC_DIR=""
STAGE_DIR=""
stamp_ok=0

new_token() {
  _t="$(od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n' || true)"
  case "$_t" in
    ''|*[!0-9a-f]*) _t="t$(date +%s)$$" ;;
  esac
  printf '%s' "$_t"
}

hash_string() {
  if [ -n "$SHA_TOOL" ]; then
    if [ "$SHA_TOOL" = "sha256sum" ]; then
      printf '%s' "$1" | sha256sum | cut -d' ' -f1
    else
      printf '%s' "$1" | shasum -a 256 | cut -d' ' -f1
    fi
  else
    printf '%s' "$1" | cksum | awk '{print $1}'
  fi
}

mode_of() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1" 2>/dev/null || true; }
cmp_state() { _rc=0; cmp -s "$1" "$2" 2>/dev/null || _rc=$?; return $_rc; }
nlink_of() { stat -c '%h' "$1" 2>/dev/null || stat -f '%l' "$1" 2>/dev/null || echo 1; }
inode_of() { stat -c '%i' "$1" 2>/dev/null || stat -f '%i' "$1" 2>/dev/null || true; }
uid_of() { stat -c '%u' "$1" 2>/dev/null || stat -f '%u' "$1" 2>/dev/null || true; }

is_uint() { case "$1" in ''|*[!0-9]*) return 1 ;; *) return 0 ;; esac; }
valid_mode() { case "$1" in [0-7][0-7][0-7]|[0-7][0-7][0-7][0-7]) return 0 ;; *) return 1 ;; esac; }
field_of() { awk -F= -v k="$2" '$1 == k {print substr($0, index($0, "=") + 1); exit}' "$1" 2>/dev/null; }

private_dir_ok() {
  [ -d "$1" ] && [ ! -L "$1" ] || return 1
  _m="$(mode_of "$1")"
  valid_mode "$_m" || return 1
  [ $((0$_m & 63)) -eq 0 ] || return 1
  [ $((0$_m & 448)) -eq 448 ] || return 1
  _u="$(uid_of "$1")"
  [ -z "$_u" ] || [ "$_u" = "$(id -u)" ] || return 1
  return 0
}

ensure_recovery_dirs() {
  # Reject linked, shared or unsafe storage BEFORE any live change.
  if [ -e "$HOME/.tortoise" ] || [ -L "$HOME/.tortoise" ]; then
    [ -L "$HOME/.tortoise" ] && return 1
    [ -d "$HOME/.tortoise" ] || return 1
  else
    _ou="$(umask)"; umask 077
    mkdir -p "$HOME/.tortoise" || { umask "$_ou"; return 1; }
    umask "$_ou"
  fi
  if [ -e "$RECOVERY_ROOT" ] || [ -L "$RECOVERY_ROOT" ]; then
    private_dir_ok "$RECOVERY_ROOT" || return 1
  else
    _ou="$(umask)"; umask 077
    mkdir -p "$RECOVERY_ROOT" || { umask "$_ou"; return 1; }
    umask "$_ou"
    chmod 700 "$RECOVERY_ROOT" 2>/dev/null || return 1
    private_dir_ok "$RECOVERY_ROOT" || return 1
  fi
  _phys="$(cd -P "$DEST" 2>/dev/null && pwd -P)" || return 1
  _key="$(hash_string "$_phys")"
  case "$_key" in ''|*[!0-9A-Za-z]*) return 1 ;; esac
  REC_DIR="$RECOVERY_ROOT/$_key"
  if [ -e "$REC_DIR" ] || [ -L "$REC_DIR" ]; then
    private_dir_ok "$REC_DIR" || return 1
  else
    _ou="$(umask)"; umask 077
    mkdir -p "$REC_DIR" || { umask "$_ou"; return 1; }
    umask "$_ou"
    chmod 700 "$REC_DIR" 2>/dev/null || return 1
    private_dir_ok "$REC_DIR" || return 1
  fi
  return 0
}

# Reservation / opaque pending identifier ---------------------------------
write_marker_tmp() { # $1 path, $2 id, $3 state
  printf 'id=%s\nhost=%s\npid=%s\nstate=%s\n' "$2" "$HOST_NAME" "$$" "$3" > "$1"
  chmod 600 "$1" 2>/dev/null || true
}

acquire_reservation() {
  LOCK_TOKEN="$(new_token)"
  _tmp="$(mktemp "$DEST/.tortoise-skills.res.XXXXXX" 2>/dev/null || true)"
  [ -n "$_tmp" ] || return 1
  write_marker_tmp "$_tmp" "$LOCK_TOKEN" active
  _tries=0
  while [ "$_tries" -lt 6 ]; do
    _tries=$((_tries + 1))
    if ln "$_tmp" "$PENDING_MARKER" 2>/dev/null; then
      rm -f "$_tmp"
      LOCK_ACQUIRED=1
      return 0
    fi
    if [ -L "$PENDING_MARKER" ] || [ ! -f "$PENDING_MARKER" ]; then
      rm -f "$_tmp"; return 1
    fi
    _oh="$(field_of "$PENDING_MARKER" host)"
    _op="$(field_of "$PENDING_MARKER" pid)"
    _oi="$(field_of "$PENDING_MARKER" id)"
    _os="$(field_of "$PENDING_MARKER" state)"
    case "$_oi" in ''|*[!0-9A-Za-z_-]*) rm -f "$_tmp"; return 2 ;; esac
    if [ "$_oh" = "$HOST_NAME" ] && is_uint "$_op" && [ "$_op" != "$$" ] \
       && ! kill -0 "$_op" 2>/dev/null; then
      _stale="$DEST/.tortoise-skills.stale.$$"
      if mv "$PENDING_MARKER" "$_stale" 2>/dev/null; then
        if [ "$(field_of "$_stale" id)" = "$_oi" ]; then
          if [ "${_os:-active}" = "pending" ] && [ ! -d "$REC_DIR/pending-$_oi" ]; then
            ln "$_stale" "$PENDING_MARKER" 2>/dev/null || cp "$_stale" "$PENDING_MARKER" 2>/dev/null || true
            rm -f "$_stale" "$_tmp"
            LOCK_MISSING_PENDING_ID="$_oi"
            return 3
          fi
          rm -f "$_stale"
        else
          ln "$_stale" "$PENDING_MARKER" 2>/dev/null || true
          rm -f "$_stale"
          rm -f "$_tmp"; return 2
        fi
      fi
      # Keep the pending id (if this was an interrupted pending change) so the
      # recovery record stays findable; active reservations may keep their id.
      printf 'id=%s\nhost=%s\npid=%s\nstate=%s\n' "$_oi" "$HOST_NAME" "$$" "${_os:-active}" > "$_tmp"
      chmod 600 "$_tmp" 2>/dev/null || true
      LOCK_TOKEN="$_oi"
      LOCK_OLD_STATE="${_os:-active}"
      continue
    fi
    LOCK_OWNER_HOST="$_oh"; LOCK_OWNER_PID="$_op"
    rm -f "$_tmp"
    return 2
  done
  rm -f "$_tmp"
  return 1
}

set_marker_state() { # $1 state
  _tmp="$DEST/.tortoise-skills.res.XXXXXX"
  _t2="$(mktemp "$_tmp" 2>/dev/null || true)"
  [ -n "$_t2" ] || return 1
  write_marker_tmp "$_t2" "$LOCK_TOKEN" "$1"
  if mv -f "$_t2" "$PENDING_MARKER" 2>/dev/null; then return 0; fi
  rm -f "$_t2"; return 1
}

release_reservation() {
  if [ "$LOCK_ACQUIRED" = "1" ] && [ -f "$PENDING_MARKER" ] && [ ! -L "$PENDING_MARKER" ]; then
    if [ "$(field_of "$PENDING_MARKER" id)" = "$LOCK_TOKEN" ]; then
      rm -f "$PENDING_MARKER"
    fi
  fi
  LOCK_ACQUIRED=0
}

clean_stage_dir() {
  if [ -n "$STAGE_DIR" ]; then
    case "$STAGE_DIR" in
      "$DEST"/.tortoise-skills.stage-*) rm -rf "$STAGE_DIR" 2>/dev/null || true ;;
    esac
  fi
  STAGE_DIR=""
}

cleanup_on_abort() {
  rc="$1"
  if [ "$PENDING_ACTIVE" = "0" ]; then
    clean_stage_dir
    release_reservation
  fi
  exit "$rc"
}

# Tool declarations -------------------------------------------------------
approved_tools_for() {
  case "$1" in
    how-to-use-tortoise) printf '%s' "read write edit bash grep find" ;;
    tortoise-decide) printf '%s' "read write bash grep" ;;
    tortoise-file-finding) printf '%s' "mcp__tortoise__tortoise_create_entity mcp__tortoise__tortoise_register_source mcp__tortoise__tortoise_link_entities mcp__tortoise__tortoise_search_knowledge mcp__tortoise__tortoise_graph_overview" ;;
    *) return 1 ;;
  esac
}

frontmatter_of() {
  [ -f "$1" ] && [ ! -L "$1" ] || return 1
  _first="$(head -n 1 "$1" 2>/dev/null | tr -d '\r')"
  [ "$_first" = "---" ] || return 1
  _close="$(awk 'NR > 1 && $0 ~ /^---[ \t]*\r?$/ {print NR; exit}' "$1")"
  [ -n "$_close" ] || return 1
  awk -v c="$_close" 'NR > 1 && NR < c {print}' "$1"
}

validate_payload_file() { # file skill
  [ -f "$1" ] && [ ! -L "$1" ] || return 1
  _fm="$(frontmatter_of "$1")" || return 1
  _name_lines="$(printf '%s\n' "$_fm" | grep -c '^name:' || true)"
  [ "$_name_lines" = "1" ] || return 1
  printf '%s\n' "$_fm" | grep -qx "name: $2" || return 1
  printf '%s\n' "$_fm" | grep -q '^description: .*[^[:space:]]' || return 1
  _close="$(awk 'NR > 1 && $0 ~ /^---[ \t]*\r?$/ {print NR; exit}' "$1")"
  _body="$(awk -v c="$_close" 'NR > c && $0 !~ /^[ \t]*\r?$/ {print "yes"; exit}' "$1")"
  [ "$_body" = "yes" ] || return 1
  return 0
}

# Prints canonical sorted tool tokens; rc 0 found, 1 none, 2 ambiguous/malformed.
declaration_of() {
  _fm="$(frontmatter_of "$1")" || return 2
  _cnt=0; _val=""
  while IFS= read -r _line; do
    case "$_line" in
      allowed-tools:*)
        _cnt=$((_cnt + 1))
        _val="${_line#allowed-tools:}" ;;
    esac
  done <<EOF
$_fm
EOF
  [ "$_cnt" -eq 0 ] && return 1
  [ "$_cnt" -eq 1 ] || return 2
  case "$_val" in
    *[!A-Za-z0-9_,./:\ -]*) return 2 ;;
  esac
  _norm="$(printf '%s' "$_val" | tr ',' ' ' | tr '\t' ' ' | awk '{
    for (i = 1; i <= NF; i++) print $i
  }')"
  [ -n "$_norm" ] || return 2
  _sorted="$(printf '%s\n' "$_norm" | sed '/^$/d' | LC_ALL=C sort)"
  _dups="$(printf '%s\n' "$_sorted" | uniq -d)"
  [ -z "$_dups" ] || return 2
  printf '%s' "$_sorted" | tr '\n' ' ' | sed 's/ $//'
  return 0
}

tools_subset() { # new existing
  for _tok in $1; do
    case " $2 " in
      *" $_tok "*) ;;
      *) return 1 ;;
    esac
  done
  return 0
}

tools_difference() { # new old
  for _tok in $1; do
    case " $2 " in
      *" $_tok "*) ;;
      *) printf '%s ' "$_tok" ;;
    esac
  done
}

describe_tools() {
  _desc=""
  for _tok in $1; do
    case "$_tok" in
      edit) _part="editing files" ;;
      find) _part="finding files" ;;
      read) _part="reading files" ;;
      write) _part="writing files" ;;
      bash) _part="running shell commands" ;;
      grep) _part="searching file contents" ;;
      mcp__tortoise__tortoise_create_entity) _part="creating graph points" ;;
      mcp__tortoise__tortoise_register_source) _part="registering sources" ;;
      mcp__tortoise__tortoise_link_entities) _part="linking graph entities" ;;
      mcp__tortoise__tortoise_search_knowledge) _part="searching the graph" ;;
      mcp__tortoise__tortoise_graph_overview) _part="reading the graph overview" ;;
      *) _part="the tool '$_tok'" ;;
    esac
    if [ -n "$_desc" ]; then _desc="$_desc, $_part"; else _desc="$_part"; fi
  done
  printf '%s' "$_desc"
}

# ── Foreign-content preservation (#4327) ──────────────────────────────────
# $DEST is a SHARED, flat namespace. On the measured machine a different
# owner's tool (agent-infra) had already written three of these basenames,
# and the 2026-09-20 install replaced them verbatim: no merge, no backup, no
# message, silently stripping two machine-wide conventions carried by 95-96
# of 122 installed skills — a `subjects.team:` frontmatter key and the
# `⛔ … MUST be read in full — not skimmed.` banner + its trailing line.
#
# Chosen behaviour (research + precedent in the PR body): a `curl | bash`
# install must stay non-interactive, so a hard refusal is out; a preserving
# write is the safe default. Concretely — BACK UP a pre-existing copy once,
# then MERGE: the payload becomes the file, but every foreign frontmatter KEY
# (one the payload does not define) and every foreign seam BLOCK (the leading
# blockquote run after the frontmatter, and a trailing blockquote run after a
# `---` rule) is kept. The seams are positional on purpose: they are the only
# places an external tool can annotate a foreign file without its text being
# read as the skill's own instructions, so preserving them cannot union two
# whole documents. The positional rule is deliberately CONSERVATIVE: a banner
# is kept only when it is the blockquote run that OPENS the body (one placed
# after a `# Title` is not detected), and a trailer only when it is a
# blockquote run directly after a `---` rule (a plain-paragraph trailer is not
# detected). Widening either seam would start reading ordinary body content as
# a foreign annotation; the `.bak` still holds anything the rule misses.
#
# The merge is ADDITIVE-PRESERVING: it can retain content that is merely
# stale (the `.bak` and the printed report make that visible), whereas
# replacing deletes unrecoverable foreign content. That is the correct
# direction for a shared namespace.
#
# merge_skill_file <incoming-payload> <existing-file> <report-file>
#   → merged content on stdout; one `preserved-*` line per kept item in the
#     report file.
merge_skill_file() {
  awk -v rpt="$3" '
    function keyof(s) {
      if (s ~ /^[A-Za-z0-9_.-]+:/) return substr(s, 1, index(s, ":") - 1)
      return ""
    }
    FNR == 1 { f++ }
    { if (f == 1) p[++pn] = $0; else e[++en] = $0 }
    END {
      printf "" > rpt

      # frontmatter bounds: opening `---` … next `---`
      if (pn >= 1 && p[1] ~ /^---[ \t]*$/)
        for (i = 2; i <= pn; i++) if (p[i] ~ /^---[ \t]*$/) { p_end = i; break }
      if (en >= 1 && e[1] ~ /^---[ \t]*$/)
        for (i = 2; i <= en; i++) if (e[i] ~ /^---[ \t]*$/) { e_end = i; break }

      # payload + existing frontmatter entries (a key owns its indented
      # continuation lines, so block lists survive intact)
      for (i = 2; i < p_end; i++) {
        k = keyof(p[i])
        if (k != "") { pfn++; pk[pfn] = k; ptxt[pfn] = p[i]; pset[k] = 1 }
        else if (pfn > 0) ptxt[pfn] = ptxt[pfn] "\n" p[i]
      }
      for (i = 2; i < e_end; i++) {
        k = keyof(e[i])
        if (k != "") { efn++; ek[efn] = k; etxt[efn] = e[i] }
        else if (efn > 0) etxt[efn] = etxt[efn] "\n" e[i]
      }

      # every payload body line — the "is this already ours?" test
      pbs = p_end + 1
      for (i = pbs; i <= pn; i++) pbody[p[i]] = 1
      ebs = e_end + 1

      # ── frontmatter: payload keys, then foreign keys appended ─────
      if (p_end > 0) {
        print p[1]
        for (i = 1; i <= pfn; i++) print ptxt[i]
        for (i = 1; i <= efn; i++)
          if (!(ek[i] in pset)) {
            print etxt[i]
            printf "preserved-frontmatter: %s\n", ek[i] > rpt
          }
        print p[p_end]
      }

      # ── foreign banner: leading blockquote run of the existing body ──
      j = ebs
      while (j <= en && e[j] ~ /^[ \t]*$/) j++
      runn = 0
      while (j <= en && (e[j] ~ /^[ \t]*>/ || e[j] ~ /^[ \t]*$/)) {
        runn++; run[runn] = e[j]; j++
      }
      # keep the blockquote lines not already ours, plus the blank lines that
      # separated them (a two-paragraph banner stays two paragraphs)
      lastkept = 0
      for (i = 1; i <= runn; i++)
        if (run[i] ~ /^[ \t]*>/ && !(run[i] in pbody)) {
          if (lastkept > 0) {
            gap = 0
            for (jj = lastkept + 1; jj < i; jj++)
              if (run[jj] ~ /^[ \t]*$/) gap = 1
            if (gap) { fpre++; fpreline[fpre] = "" }
          }
          fpre++; fpreline[fpre] = run[i]
          lastkept = i
        }
      if (fpre > 0) {
        for (i = 1; i <= fpre; i++) print fpreline[i]
        print ""
        printf "preserved-banner: %d line(s)\n", fpre > rpt
        # the banner now occupies the payload own leading blank, so do not
        # emit it twice (keeps the merged shape identical across re-runs)
        while (pbs <= pn && p[pbs] ~ /^[ \t]*$/) pbs++
      }

      # ── payload body ─────────────────────────────────────────────
      for (i = pbs; i <= pn; i++) print p[i]

      # ── foreign trailer: trailing blockquote run after a `---` rule ──
      # Keep the whole quoted block after the rule, including blank lines
      # BETWEEN its quoted paragraphs (not a trailing blank, and not a blank
      # outside a quoted block). A plain body quotation without a preceding
      # `---` rule is not a trailer.
      k = en
      while (k >= ebs && e[k] ~ /^[ \t]*$/) k--
      if (k >= ebs && e[k] ~ /^[ \t]*>/) {
        bstart = k
        j = k
        while (j >= ebs && (e[j] ~ /^[ \t]*>/ || e[j] ~ /^[ \t]*$/)) {
          if (e[j] ~ /^[ \t]*>/) bstart = j
          j--
        }
        if (j >= ebs && e[j] ~ /^---[ \t]*$/) {
          lastkept = 0
          for (i = bstart; i <= k; i++) {
            if (e[i] ~ /^[ \t]*>/ && !(e[i] in pbody)) {
              if (lastkept > 0)
                for (jj = lastkept + 1; jj < i; jj++)
                  if (e[jj] ~ /^[ \t]*$/) { fepi++; fepiline[fepi] = "" }
              fepi++; fepiline[fepi] = e[i]
              lastkept = i
            }
          }
        }
      }
      if (fepi > 0) {
        print "---"
        for (i = 1; i <= fepi; i++) print fepiline[i]
        printf "preserved-trailer: %d line(s)\n", fepi > rpt
      }
    }
  ' "$1" "$2"
}

# Pending records and recovery ---------------------------------------------
copy_pair() { # src prefix
  _src="$1"; _pre="$2"
  _m="$(mode_of "$_src")"
  valid_mode "$_m" || return 1
  printf '1\n' > "${_pre}.present"
  printf '%s\n' "$_m" > "${_pre}.mode"
  cp "$_src" "${_pre}.copy1" || return 1
  cp "$_src" "${_pre}.copy2" || return 1
  chmod 600 "${_pre}.copy1" "${_pre}.copy2" 2>/dev/null || true
  cmp_state "$_src" "${_pre}.copy1" || return 1
  cmp_state "$_src" "${_pre}.copy2" || return 1
  cmp_state "${_pre}.copy1" "${_pre}.copy2" || return 1
  [ "$(inode_of "${_pre}.copy1")" != "$(inode_of "${_pre}.copy2")" ] || return 1
  return 0
}

write_absent_pair() { # prefix
  printf '0\n' > "$1.present"
  printf '\n' > "$1.mode"
  : > "$1.copy1"
  : > "$1.copy2"
}

meta_get() { field_of "$1/meta" "$2"; }
meta_set() { # dir key value
  _d="$1"; _k="$2"; _v="$3"
  _t="$_d/meta.tmp.$$"
  awk -F= -v k="$_k" '$1 != k' "$_d/meta" 2>/dev/null > "$_t" || return 1
  printf '%s=%s\n' "$_k" "$_v" >> "$_t" || return 1
  chmod 600 "$_t" 2>/dev/null || true
  mv -f "$_t" "$_d/meta"
}

generate_integrity() { # dir
  _d="$1"
  _t="$_d/integrity.tmp.$$"
  : > "$_t" || return 1
  for _f in "$_d"/*; do
    [ -f "$_f" ] || continue
    _b="${_f##*/}"
    case "$_b" in integrity|integrity.tmp.*|meta|meta.tmp.*|setaside-receipt|*.new) continue ;; esac
    if [ -n "$SHA_TOOL" ]; then
      _h="$(sha256_of "$_f" 2>/dev/null || true)"
      [ -n "$_h" ] || { rm -f "$_t"; return 1; }
      printf '%s=%s\n' "$_b" "$_h" >> "$_t"
    else
      printf '%s=\n' "$_b" >> "$_t"
    fi
  done
  chmod 600 "$_t" 2>/dev/null || true
  mv -f "$_t" "$_d/integrity"
}

verify_pending_integrity() { # dir
  _d="$1"
  [ -d "$_d" ] && [ ! -L "$_d" ] || return 1
  private_dir_ok "$_d" || return 1
  [ -f "$_d/meta" ] && [ ! -L "$_d/meta" ] || return 1
  [ -f "$_d/integrity" ] && [ ! -L "$_d/integrity" ] || return 1
  while IFS= read -r _ln; do
    case "$_ln" in *=*) _n="${_ln%%=*}"; _w="${_ln#*=}" ;; *) return 1 ;; esac
    case "$_n" in ''|*/*|.*|*..*) return 1 ;; esac
    _f="$_d/$_n"
    [ -f "$_f" ] && [ ! -L "$_f" ] || return 1
    if [ -n "$SHA_TOOL" ]; then
      _g="$(sha256_of "$_f" 2>/dev/null || true)"
      [ -n "$_g" ] && [ "$_g" = "$_w" ] || return 1
    fi
  done < "$_d/integrity"
  for _s in "${SKILLS[@]}"; do
    for _pre in prior proposed; do
      for _suf in present mode copy1 copy2; do
        _n="$_pre-$_s.$_suf"
        [ -f "$_d/$_n" ] && [ ! -L "$_d/$_n" ] || return 1
        grep -q "^$_n=" "$_d/integrity" 2>/dev/null || return 1
      done
      cmp -s "$_d/$_pre-$_s.copy1" "$_d/$_pre-$_s.copy2" || return 1
      [ "$(inode_of "$_d/$_pre-$_s.copy1")" != "$(inode_of "$_d/$_pre-$_s.copy2")" ] || return 1
      _pv="$(cat "$_d/$_pre-$_s.present" 2>/dev/null || true)"
      case "$_pv" in 0|1) ;; *) return 1 ;; esac
      _pm="$(cat "$_d/$_pre-$_s.mode" 2>/dev/null || true)"
      if [ "$_pv" = "1" ]; then valid_mode "$_pm" || return 1; fi
    done
  done
  for _pre in receipt-prior receipt-proposed; do
    for _suf in present mode copy1 copy2; do
      _n="$_pre.$_suf"
      [ -f "$_d/$_n" ] && [ ! -L "$_d/$_n" ] || return 1
      grep -q "^$_n=" "$_d/integrity" 2>/dev/null || return 1
    done
    cmp -s "$_d/$_pre.copy1" "$_d/$_pre.copy2" || return 1
    [ "$(inode_of "$_d/$_pre.copy1")" != "$(inode_of "$_d/$_pre.copy2")" ] || return 1
    _pv="$(cat "$_d/$_pre.present" 2>/dev/null || true)"
    case "$_pv" in 0|1) ;; *) return 1 ;; esac
    _pm="$(cat "$_d/$_pre.mode" 2>/dev/null || true)"
    if [ "$_pv" = "1" ]; then valid_mode "$_pm" || return 1; fi
  done
  return 0
}

matches_prefix() { # file prefix
  _f="$1"; _pre="$2"
  _pv="$(cat "$_pre.present" 2>/dev/null || echo 2)"
  _pm="$(cat "$_pre.mode" 2>/dev/null || true)"
  if [ "$_pv" = "0" ]; then
    if [ ! -e "$_f" ] && [ ! -L "$_f" ]; then return 0; fi
    return 1
  fi
  [ "$_pv" = "1" ] || return 1
  [ -f "$_f" ] && [ ! -L "$_f" ] || return 1
  [ "$(nlink_of "$_f")" = "1" ] || return 1
  [ "$(mode_of "$_f")" = "$_pm" ] || return 1
  cmp -s "$_f" "$_pre.copy1" || return 1
  return 0
}

classify_skill_state() { # file penddir skill
  _f="$1"; _d="$2"; _s="$3"
  if matches_prefix "$_f" "$_d/prior-$_s"; then
    printf 'prior'
  elif matches_prefix "$_f" "$_d/proposed-$_s"; then
    printf 'proposed'
  else
    printf 'conflict'
  fi
}

classify_receipt_state() { # penddir
  _d="$1"
  if matches_prefix "$STAMP" "$_d/receipt-prior"; then
    printf 'prior'
    return 0
  fi
  if matches_prefix "$STAMP" "$_d/receipt-proposed"; then
    printf 'proposed'
    return 0
  fi
  _pp="$(cat "$_d/receipt-prior.present" 2>/dev/null || true)"
  if [ "$_pp" = "1" ] && [ ! -e "$STAMP" ] && [ ! -L "$STAMP" ]; then
    printf 'parked'
    return 0
  fi
  printf 'conflict'
}

# Recover or undo a pending change. Leaves the reservation active (state=active)
# so the caller can continue with the same exclusive lock or release it on exit.
recover_pending() { # token
  _tok="$1"
  case "$_tok" in ''|*[!0-9A-Za-z_-]*) return 3 ;; esac
  PEND_DIR="$REC_DIR/pending-$_tok"
  if ! verify_pending_integrity "$PEND_DIR"; then
    echo "  ✗ pending update record is missing or damaged — no downloads and no live changes" >&2
    echo "      recovery location: $REC_DIR (pending id $_tok has no verified record)" >&2
    return 3
  fi
  _phase="$(meta_get "$PEND_DIR" phase)"
  _sd="$DEST/.tortoise-skills.stage-$_tok"
  if [ "$_phase" = "completed" ] || [ "$_phase" = "completed_advisory" ]; then
    case "$_sd" in "$DEST"/.tortoise-skills.stage-*) rm -rf "$_sd" 2>/dev/null || true ;; esac
    set_marker_state active >/dev/null 2>&1 || true
    PENDING_ACTIVE=0
    echo "  ✓ the previous skills update had completed; pending record closed" >&2
    return 0
  fi
  _conflict=0
  _any_change=0
  for _s in "${SKILLS[@]}"; do
    _st="$(classify_skill_state "$DEST/$_s/SKILL.md" "$PEND_DIR" "$_s")"
    case "$_st" in
      proposed) _any_change=1 ;;
      conflict) _conflict=1 ;;
    esac
  done
  _rst="$(classify_receipt_state "$PEND_DIR")"
  case "$_rst" in
    proposed|parked) _any_change=1 ;;
    conflict) _conflict=1 ;;
  esac
  if [ "$_conflict" = "1" ]; then
    meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
    echo "  ✗ unresolved interrupted update — a live file or receipt matches neither saved state" >&2
    echo "      your newer edits and the recovery copies were left untouched at: $PEND_DIR" >&2
    echo "      inspect and copy from that private folder before retrying; nothing was downloaded" >&2
    return 3
  fi
  if [ "$_any_change" = "0" ]; then
    # Stopped before any live replacement: discard only the verified staging files.
    case "$_sd" in "$DEST"/.tortoise-skills.stage-*) rm -rf "$_sd" 2>/dev/null || true ;; esac
    meta_set "$PEND_DIR" phase clean
    set_marker_state active >/dev/null 2>&1 || true
    PENDING_ACTIVE=0
    echo "  ✓ interrupted run stopped before changing any installed file; previous set intact" >&2
    return 0
  fi
  # An incomplete change: set aside a newly published receipt matching this attempt.
  if [ "$_rst" = "proposed" ]; then
    if [ -f "$STAMP" ] && [ ! -L "$STAMP" ]; then
      if ! mv "$STAMP" "$PEND_DIR/setaside-receipt" 2>/dev/null; then
        meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
        echo "  ✗ could not set aside the uncommitted receipt; recovered state left at: $PEND_DIR" >&2
        return 3
      fi
    fi
  fi
  # Revert only files still equal to this attempt's proposed outputs.
  for _s in "${SKILLS[@]}"; do
    _st="$(classify_skill_state "$DEST/$_s/SKILL.md" "$PEND_DIR" "$_s")"
    [ "$_st" = "proposed" ] || continue
    _pre="$PEND_DIR/prior-$_s"
    _pv="$(cat "$_pre.present")"
    _dest="$DEST/$_s/SKILL.md"
    if [ "$_pv" = "1" ]; then
      _pm="$(cat "$_pre.mode")"
      mkdir -p "$DEST/$_s" 2>/dev/null || return 3
      _sib="$(mktemp "$DEST/$_s/.SKILL.md.restore.XXXXXX" 2>/dev/null || true)"
      if [ -z "$_sib" ]; then
        meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
        echo "  ✗ could not prepare a restore file for $_s; live files and recovery copies kept at: $PEND_DIR" >&2
        return 3
      fi
      if ! cp "$_pre.copy1" "$_sib" || ! chmod "$_pm" "$_sib" 2>/dev/null || ! cmp -s "$_sib" "$_pre.copy1"; then
        rm -f "$_sib"
        meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
        echo "  ✗ could not verify the restored copy for $_s; recovery kept at: $PEND_DIR" >&2
        return 3
      fi
      if [ "$(classify_skill_state "$_dest" "$PEND_DIR" "$_s")" != "proposed" ]; then
        rm -f "$_sib"
        meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
        echo "  ✗ $_s changed while recovering; later bytes kept, recovery at: $PEND_DIR" >&2
        return 3
      fi
      if ! mv -f "$_sib" "$_dest" 2>/dev/null; then
        rm -f "$_sib"
        meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
        echo "  ✗ could not restore $_s; recovery kept at: $PEND_DIR" >&2
        return 3
      fi
    else
      if [ "$(classify_skill_state "$_dest" "$PEND_DIR" "$_s")" != "proposed" ]; then
        meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
        echo "  ✗ $_s changed while recovering; later bytes kept, recovery at: $PEND_DIR" >&2
        return 3
      fi
      if ! rm -f "$_dest" 2>/dev/null; then
        meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
        echo "  ✗ could not remove newly installed $_s; recovery kept at: $PEND_DIR" >&2
        return 3
      fi
      if [ "$(cat "$PEND_DIR/prior-$_s.dirpresent" 2>/dev/null || echo 1)" = "0" ]; then
        rmdir "$DEST/$_s" 2>/dev/null || true
      fi
    fi
  done
  # Remove a first backup THIS attempt created (restoring the exact prior state;
  # a pre-existing backup was never touched and is not removed).
  for _s in "${SKILLS[@]}"; do
    if [ -f "$PEND_DIR/backup-created-$_s" ] && [ -f "$DEST/$_s/SKILL.md.bak" ] \
       && [ ! -L "$DEST/$_s/SKILL.md.bak" ] \
       && cmp_state "$DEST/$_s/SKILL.md.bak" "$PEND_DIR/prior-$_s.copy1"; then
      rm -f "$DEST/$_s/SKILL.md.bak" 2>/dev/null || true
    fi
  done
  # Restore the exact prior receipt LAST.
  _rpv="$(cat "$PEND_DIR/receipt-prior.present")"
  if [ "$_rst" != "prior" ]; then
    if [ "$_rpv" = "1" ]; then
      _rpm="$(cat "$PEND_DIR/receipt-prior.mode")"
      _rtmp="$(mktemp "$DEST/.tortoise-stamp.restore.XXXXXX" 2>/dev/null || true)"
      if [ -z "$_rtmp" ]; then
        meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
        echo "  ✗ could not prepare the prior receipt; recovery kept at: $PEND_DIR" >&2
        return 3
      fi
      if ! cp "$PEND_DIR/receipt-prior.copy1" "$_rtmp" || ! chmod "$_rpm" "$_rtmp" 2>/dev/null \
         || ! cmp -s "$_rtmp" "$PEND_DIR/receipt-prior.copy1" || ! mv -f "$_rtmp" "$STAMP" 2>/dev/null; then
        rm -f "$_rtmp"
        meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
        echo "  ✗ could not restore the prior receipt; recovery kept at: $PEND_DIR" >&2
        return 3
      fi
    else
      if [ -e "$STAMP" ] || [ -L "$STAMP" ]; then
        if ! matches_prefix "$STAMP" "$PEND_DIR/receipt-prior"; then
          meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
          echo "  ✗ a receipt not written by this attempt appeared; left untouched, recovery at: $PEND_DIR" >&2
          return 3
        fi
      fi
    fi
  fi
  # Verify the ENTIRE prior state before clearing pending work.
  for _s in "${SKILLS[@]}"; do
    if ! matches_prefix "$DEST/$_s/SKILL.md" "$PEND_DIR/prior-$_s"; then
      meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
      echo "  ✗ prior state of $_s could not be verified; recovery kept at: $PEND_DIR" >&2
      return 3
    fi
  done
  if ! matches_prefix "$STAMP" "$PEND_DIR/receipt-prior"; then
    meta_set "$PEND_DIR" phase unresolved 2>/dev/null || true
    echo "  ✗ prior receipt could not be verified; recovery kept at: $PEND_DIR" >&2
    return 3
  fi
  case "$_sd" in "$DEST"/.tortoise-skills.stage-*) rm -rf "$_sd" 2>/dev/null || true ;; esac
  meta_set "$PEND_DIR" phase restored
  set_marker_state active >/dev/null 2>&1 || true
  PENDING_ACTIVE=0
  echo "  ✓ restored the previous complete skills set and receipt after an interrupted update" >&2
  echo "      previous files kept at: $PEND_DIR" >&2
  return 0
}

file_digest() {
  if [ -n "$SHA_TOOL" ]; then
    sha256_of "$1" 2>/dev/null || return 1
  else
    cksum < "$1" | awk '{print $1}'
  fi
}

build_receipt_file() { # output file
  {
    echo "# Tortoise skills install manifest — written by install-tortoise-skills.sh."
    echo "# Do not edit by hand; re-run the installer to refresh this stamp."
    echo "skills_version=$SKILLS_VERSION"
    echo "harness=$HARNESS"
    echo "source=$SKILLS_BASE"
    echo "skills=${SKILLS[*]}"
    case "$HARNESS" in
      codex|antigravity)
        echo "compatible_harnesses=antigravity codex" ;;
    esac
    if [ -n "$SHA_TOOL" ]; then
      for _s in "${SKILLS[@]}"; do
        printf 'sha256.%s=%s\n' "$_s" "$(sha256_of "$STAGE_DIR/$_s.proposed")"
      done
    fi
  } > "$1"
}

delivery_fail() { # message
  echo "  ✗ $1" >&2
  if [ "$PENDING_ACTIVE" = "1" ]; then
    if recover_pending "$LOCK_TOKEN"; then
      echo "      the previous complete set was restored; nothing was left half-updated" >&2
    else
      echo "      recovery conflict left for inspection at: $PEND_DIR" >&2
      trap - INT TERM HUP
      exit 1
    fi
  fi
  clean_stage_dir
  release_reservation
  trap - INT TERM HUP
  exit 1
}

run_skills_delivery() {
  trap 'cleanup_on_abort 130' INT
  trap 'cleanup_on_abort 143' TERM
  trap 'cleanup_on_abort 129' HUP

  if ! ensure_recovery_dirs; then
    delivery_fail "unsafe, linked or shared recovery storage at $RECOVERY_ROOT — nothing was changed"
  fi

  if acquire_reservation; then
    :
  else
    _arc=$?
    if [ "$_arc" = "2" ]; then
      echo "  ✗ another skills update holds the reservation for $DEST — nothing was changed" >&2
      echo "      live owner host=${LOCK_OWNER_HOST:-unknown} pid=${LOCK_OWNER_PID:-unknown}" >&2
    elif [ "$_arc" = "3" ]; then
      echo "  ✗ a pending update for this destination has no recovery record in this HOME — nothing was changed or downloaded" >&2
      echo "      pending id ${LOCK_MISSING_PENDING_ID:-unknown}; run from the HOME that started the update with its verified recovery record" >&2
    else
      echo "  ✗ could not reserve the destination $DEST — nothing was changed" >&2
    fi
    trap - INT TERM HUP
    exit 1
  fi

  _mstate="$(field_of "$PENDING_MARKER" state)"
  PENDING_ACTIVE=1
  if [ "$_mstate" = "pending" ]; then
    if ! recover_pending "$LOCK_TOKEN"; then
      trap - INT TERM HUP
      exit 1
    fi
  else
    # An abandoned active reservation is safe to take over; no pending change
    # was recorded, so no live file was replaced by that run.
    PENDING_ACTIVE=0
    rm -rf "$DEST/.tortoise-skills.stage-$LOCK_TOKEN" 2>/dev/null || true
  fi

  STAGE_DIR="$DEST/.tortoise-skills.stage-$LOCK_TOKEN"
  _ou="$(umask)"; umask 077
  if ! mkdir "$STAGE_DIR" 2>/dev/null; then
    umask "$_ou"
    delivery_fail "could not create a private staging directory beside $DEST"
  fi
  umask "$_ou"
  chmod 700 "$STAGE_DIR" 2>/dev/null || true

  # 1) Download and validate ALL three payloads before touching the destination.
  for s in "${SKILLS[@]}"; do
    _tmp="$(mktemp "$STAGE_DIR/$s.raw.XXXXXX" 2>/dev/null || true)"
    if [ -z "$_tmp" ] || ! curl -fsSL --max-time 20 "$SKILLS_BASE/$s/SKILL.md" -o "$_tmp" \
        || [ -L "$_tmp" ]; then
      [ -n "$_tmp" ] && rm -f "$_tmp"
      delivery_fail "$s — download failed ($SKILLS_BASE/$s/SKILL.md); no installed files were changed"
    fi
    if ! grep -q "^name: $s$" "$_tmp" 2>/dev/null; then
      rm -f "$_tmp"
      delivery_fail "$s — download failed or payload was not the skill file ($SKILLS_BASE/$s/SKILL.md)"
    fi
    if ! validate_payload_file "$_tmp" "$s"; then
      rm -f "$_tmp"
      delivery_fail "$s — payload was incomplete or empty ($SKILLS_BASE/$s/SKILL.md); no installed files were changed"
    fi
    mv "$_tmp" "$STAGE_DIR/$s.raw" || delivery_fail "$s — could not stage downloaded payload"

    _dest="$DEST/$s/SKILL.md"
    if [ -L "$_dest" ]; then
      delivery_fail "$s — destination $dest is a link; refusing to follow or replace it"
    fi
    if [ -e "$_dest" ] && [ ! -f "$_dest" ]; then
      delivery_fail "$s — destination $dest is not a regular file"
    fi
    if [ -f "$_dest" ] && [ "$(nlink_of "$_dest")" != "1" ]; then
      delivery_fail "$s — destination $dest is hardlinked; refusing to split or replace it"
    fi
  done

  # 2) Build proposed outputs (merge against existing, never live-write yet).
  for s in "${SKILLS[@]}"; do
    _dest="$DEST/$s/SKILL.md"
    _raw="$STAGE_DIR/$s.raw"
    _prop="$STAGE_DIR/$s.proposed"
    _rep="$STAGE_DIR/$s.report"
    if [ -f "$_dest" ]; then
      printf '1\n' > "$STAGE_DIR/$s.existed"
      if ! merge_skill_file "$_raw" "$_dest" "$_rep" > "$_prop"; then
        delivery_fail "$s — could not merge into the existing $dest"
      fi
    else
      printf '0\n' > "$STAGE_DIR/$s.existed"
      cp "$_raw" "$_prop" || delivery_fail "$s — could not prepare the payload"
      : > "$_rep"
    fi
    if ! validate_payload_file "$_prop" "$s"; then
      delivery_fail "$s — prepared merged payload is incomplete or empty"
    fi
  done

  # 3) Compare tool declarations against the reviewed public ceiling and the
  # existing destination (an additional limit on an update).
  _needs_consent=0
  _had_tty=0
  _consent_key_src=""
  _summary_file="$STAGE_DIR/consent.txt"
  : > "$_summary_file"
  for s in "${SKILLS[@]}"; do
    _dest="$DEST/$s/SKILL.md"
    _prop="$STAGE_DIR/$s.proposed"
    _approved="$(approved_tools_for "$s")" || delivery_fail "$s — no reviewed tool ceiling is defined"
    if _new="$(declaration_of "$_prop")"; then
      _nrc=0
    else
      _nrc=$?
      _new=""
    fi
    if [ "$_nrc" = "2" ]; then
      delivery_fail "$s — ambiguous or malformed allowed-tools declaration in the prepared payload"
    fi
    if ! tools_subset "$_new" "$_approved"; then
      delivery_fail "$s — requested tools are outside the reviewed public release tools: $(_added=$(tools_difference "$_new" "$_approved"); echo "$_added")"
    fi
    _old=""
    _existed="$(cat "$STAGE_DIR/$s.existed")"
    if [ "$_existed" = "1" ]; then
      if _old="$(declaration_of "$_dest")"; then
        _orc=0
      else
        _orc=$?
        _old=""
      fi
      if [ "$_orc" = "2" ]; then
        delivery_fail "$s — existing $dest has an ambiguous or malformed allowed-tools declaration"
      fi
    fi
    if [ "$_existed" = "1" ]; then
      _crc=0
      cmp_state "$_dest" "$_prop" || _crc=$?
      if [ "$_crc" = "2" ]; then
        delivery_fail "$s — could not compare the existing destination with the prepared payload"
      elif [ "$_crc" = "1" ]; then
        printf 'write\n' > "$STAGE_DIR/$s.action"
      else
        printf 'keep\n' > "$STAGE_DIR/$s.action"
      fi
    else
      printf 'write\n' > "$STAGE_DIR/$s.action"
    fi
    _added="$(tools_difference "$_new" "$_old")"
    printf '%s' "$_added" > "$STAGE_DIR/$s.added"
    if [ "$_existed" = "1" ] && [ "$(cat "$STAGE_DIR/$s.action")" = "write" ] && [ -n "$_added" ]; then
      _needs_consent=1
      _plain="$(describe_tools "$_added")"
      {
        echo "  $s: adds $_added"
        echo "    This lets the skill use $_plain."
      } >> "$_summary_file"
      _consent_key_src="${_consent_key_src}$s|$_old|$_new|$(file_digest "$_prop")"$'\n'
    fi
    if [ "$_existed" = "1" ]; then
      _pm="$(mode_of "$_dest")"
      valid_mode "$_pm" || delivery_fail "$s — could not read the mode of $dest"
    else
      _pm="644"
    fi
    printf '%s\n' "$_pm" > "$STAGE_DIR/$s.mode"
    # Drift warnings (kept for the report after the complete update succeeds).
    : > "$STAGE_DIR/$s.warn"
    if [ "$_existed" = "1" ] && [ "$(cat "$STAGE_DIR/$s.action")" = "write" ]; then
      _recorded=""
      if [ -f "$STAMP" ] && [ ! -L "$STAMP" ]; then
        _recorded="$(awk -F= -v k="sha256.$s" '$1 == k {print $2; exit}' "$STAMP" 2>/dev/null || true)"
      fi
      _diskh="$(sha256_of "$_dest" 2>/dev/null || true)"
      if [ -n "$_recorded" ] && [ -n "$_diskh" ] && [ "$_diskh" != "$_recorded" ]; then
        printf '%s\n' "  ⚠ $s — installed copy was edited locally; merging over it" > "$STAGE_DIR/$s.warn"
      elif [ -z "$_recorded" ]; then
        printf '%s\n' "  ⚠ $s — merging over a differing on-disk copy from an older/manual install" > "$STAGE_DIR/$s.warn"
      fi
    fi
  done

  # 4) One plain-language choice ONLY for newly requested access on an existing
  # installation. Ordinary compatible updates never prompt.
  build_receipt_file "$STAGE_DIR/receipt.proposed"
  if [ "$_needs_consent" = "1" ]; then
    _ckey="$(hash_string "$_consent_key_src")"
    _cfile="$REC_DIR/consent-$_ckey"
    _accepted=0
    if [ -f "$_cfile" ] && [ ! -L "$_cfile" ]; then
      _accepted=1
    else
      if exec 9<>/dev/tty 2>/dev/null; then
        _had_tty=1
        {
          echo ""
          echo "Tortoise skills update requests new access:"
          cat "$_summary_file"
          printf 'Keep your current files and accept this access change? [y/N] '
        } >&9
        IFS= read -r _ans <&9 || _ans=""
        exec 9>&- 9<&-
        case "$_ans" in
          [Yy]|[Yy][Ee][Ss]) _accepted=1 ;;
        esac
      fi
      if [ "$_accepted" = "1" ]; then
        printf 'accepted\n' > "$_cfile" 2>/dev/null || true
        chmod 600 "$_cfile" 2>/dev/null || true
      fi
    fi
    if [ "$_accepted" != "1" ]; then
      if [ "$_had_tty" = "1" ]; then
        echo "  ✗ new tool access was declined — the previous working set is unchanged" >&2
      else
        echo "Tortoise skills update requests new access:" >&2
        cat "$_summary_file" >&2
        echo "  ✗ new tool access needs an interactive decision, but no terminal is available — the previous working set is unchanged" >&2
        echo "      review the requested tools above and re-run interactively to accept or decline" >&2
      fi
      clean_stage_dir
      release_reservation
      trap - INT TERM HUP
      exit 1
    fi
  fi

  # 5) Decide whether there is any live or receipt change at all.
  _any_update=0
  for s in "${SKILLS[@]}"; do
    [ "$(cat "$STAGE_DIR/$s.action")" = "write" ] && _any_update=1
  done
  _receipt_changed=0
  if [ -f "$STAMP" ] && [ ! -L "$STAMP" ] && cmp -s "$STAMP" "$STAGE_DIR/receipt.proposed"; then
    _receipt_changed=0
  else
    _receipt_changed=1
  fi
  if [ "$_any_update" = "0" ] && [ "$_receipt_changed" = "0" ]; then
    for s in "${SKILLS[@]}"; do
      echo "  ✓ $s (already current)"
    done
    stamp_ok=1
    clean_stage_dir
    release_reservation
    trap - INT TERM HUP
    return 0
  fi

  # 6) Snapshot the verified prior state, proposed outputs and pending change
  # before any live change or first backup.
  _newtok="$(new_token)"
  _guard=0
  while [ -e "$REC_DIR/pending-$_newtok" ] && [ "$_guard" -lt 5 ]; do
    _newtok="$(new_token)"; _guard=$((_guard + 1))
  done
  LOCK_TOKEN="$_newtok"
  _mtmp="$(mktemp "$DEST/.tortoise-skills.res.XXXXXX" 2>/dev/null || true)"
  if [ -z "$_mtmp" ]; then delivery_fail "could not update the destination reservation"; fi
  write_marker_tmp "$_mtmp" "$LOCK_TOKEN" active
  if ! mv -f "$_mtmp" "$PENDING_MARKER" 2>/dev/null; then
    rm -f "$_mtmp"
    delivery_fail "could not update the destination reservation"
  fi
  PEND_DIR="$REC_DIR/pending-$LOCK_TOKEN"
  _ou="$(umask)"; umask 077
  if ! mkdir "$PEND_DIR" 2>/dev/null; then
    umask "$_ou"
    delivery_fail "could not create the private recovery record"
  fi
  umask "$_ou"
  chmod 700 "$PEND_DIR" 2>/dev/null || delivery_fail "could not protect the private recovery record"

  for s in "${SKILLS[@]}"; do
    _dest="$DEST/$s/SKILL.md"
    if [ -f "$_dest" ]; then
      copy_pair "$_dest" "$PEND_DIR/prior-$s" || delivery_fail "could not verify the saved previous copy of $s"
    else
      write_absent_pair "$PEND_DIR/prior-$s"
    fi
    if [ -d "$DEST/$s" ]; then printf '1\n' > "$PEND_DIR/prior-$s.dirpresent"; else printf '0\n' > "$PEND_DIR/prior-$s.dirpresent"; fi
    copy_pair "$STAGE_DIR/$s.proposed" "$PEND_DIR/proposed-$s" || delivery_fail "could not verify the prepared copy of $s"
    printf '%s\n' "$(cat "$STAGE_DIR/$s.mode")" > "$PEND_DIR/proposed-$s.mode"
  done
  _prior_stamp=0
  if [ -f "$STAMP" ] && [ ! -L "$STAMP" ]; then
    copy_pair "$STAMP" "$PEND_DIR/receipt-prior" || delivery_fail "could not verify the saved previous receipt"
    _prior_stamp=1
  else
    write_absent_pair "$PEND_DIR/receipt-prior"
  fi
  copy_pair "$STAGE_DIR/receipt.proposed" "$PEND_DIR/receipt-proposed" || delivery_fail "could not verify the prepared receipt"
  printf '644\n' > "$PEND_DIR/receipt-proposed.mode"
  {
    printf 'id=%s\n' "$LOCK_TOKEN"
    printf 'phase=prepared\n'
    printf 'prior_receipt_present=%s\n' "$_prior_stamp"
    printf 'final_receipt_present=1\n'
  } > "$PEND_DIR/meta"
  chmod 600 "$PEND_DIR/meta" 2>/dev/null || true
  chmod 600 "$PEND_DIR"/* 2>/dev/null || true
  generate_integrity "$PEND_DIR" || delivery_fail "could not record the recovery integrity data"
  verify_pending_integrity "$PEND_DIR" || delivery_fail "the saved recovery record did not verify"
  if ! set_marker_state pending; then
    delivery_fail "could not mark the pending update by the destination"
  fi
  PENDING_ACTIVE=1

  # Park the old regular receipt so it cannot advertise a partial set.
  if [ -f "$STAMP" ] && [ ! -L "$STAMP" ]; then
    rm -f "$STAMP" 2>/dev/null || delivery_fail "could not park the old receipt"
    [ ! -e "$STAMP" ] && [ ! -L "$STAMP" ] || delivery_fail "could not park the old receipt"
  elif [ -L "$STAMP" ]; then
    # A planted stamp link is replaced without following it.
    rm -f "$STAMP" 2>/dev/null || true
  fi
  meta_set "$PEND_DIR" phase parked || delivery_fail "could not record the parked receipt state"
  verify_pending_integrity "$PEND_DIR" || delivery_fail "the saved recovery record changed before replacement"
  for s in "${SKILLS[@]}"; do
    cp "$STAGE_DIR/$s.action" "$PEND_DIR/$s.action" || delivery_fail "could not keep the prepared action for $s"
    cp "$STAGE_DIR/$s.report" "$PEND_DIR/$s.report" || delivery_fail "could not keep the merge report for $s"
    cp "$STAGE_DIR/$s.warn" "$PEND_DIR/$s.warn" || delivery_fail "could not keep the drift report for $s"
  done
  chmod 600 "$PEND_DIR"/* 2>/dev/null || true
  clean_stage_dir

  # 7) Recheck each destination and replace with a prepared sibling on the same
  # filesystem. First backup is created once, without clobbering a racing file.
  : > "$PEND_DIR/messages"
  for s in "${SKILLS[@]}"; do
    _dest="$DEST/$s/SKILL.md"
    _act="$(cat "$PEND_DIR/$s.action")"
    if [ "$_act" = "keep" ]; then
      printf '  ✓ %s (already current)\n' "$s" >> "$PEND_DIR/messages"
      continue
    fi
    if ! matches_prefix "$_dest" "$PEND_DIR/prior-$s"; then
      delivery_fail "$s — destination changed before replacement; later changes preserved"
    fi
    _prior_present="$(cat "$PEND_DIR/prior-$s.present")"
    _new_backup=0
    if [ "$_prior_present" = "1" ]; then
      if [ ! -e "$_dest.bak" ] && [ ! -L "$_dest.bak" ]; then
        _btmp="$(mktemp "$DEST/$s/.SKILL.md.bak.XXXXXX" 2>/dev/null || true)"
        if [ -z "$_btmp" ] || ! cp -p "$_dest" "$_btmp" || ! cmp -s "$_btmp" "$_dest"; then
          [ -n "$_btmp" ] && rm -f "$_btmp"
          delivery_fail "$s — could not prepare the first backup"
        fi
        if ln "$_btmp" "$_dest.bak" 2>/dev/null; then
          _new_backup=1
        elif [ -e "$_dest.bak" ] || [ -L "$_dest.bak" ]; then
          _new_backup=0
        else
          rm -f "$_btmp"
          delivery_fail "$s — could not create the first backup without clobbering"
        fi
        rm -f "$_btmp"
        if [ "$_new_backup" = "1" ] && ! cmp -s "$_dest.bak" "$PEND_DIR/prior-$s.copy1"; then
          delivery_fail "$s — the first backup did not verify"
        fi
        if [ "$_new_backup" = "1" ]; then
          printf '1\n' > "$PEND_DIR/backup-created-$s"
          chmod 600 "$PEND_DIR/backup-created-$s" 2>/dev/null || true
        fi
      fi
    fi
    mkdir -p "$DEST/$s" || delivery_fail "$s — could not create its skill directory"
    _prop_mode="$(cat "$PEND_DIR/proposed-$s.mode")"
    _sib="$(mktemp "$DEST/$s/.SKILL.md.new.XXXXXX" 2>/dev/null || true)"
    if [ -z "$_sib" ] || ! cp "$PEND_DIR/proposed-$s.copy1" "$_sib" \
        || ! chmod "$_prop_mode" "$_sib" 2>/dev/null || ! cmp -s "$_sib" "$PEND_DIR/proposed-$s.copy1"; then
      [ -n "$_sib" ] && rm -f "$_sib"
      delivery_fail "$s — could not prepare its replacement file"
    fi
    if ! matches_prefix "$_dest" "$PEND_DIR/prior-$s"; then
      rm -f "$_sib"
      delivery_fail "$s — destination changed before replacement; later changes preserved"
    fi
    if ! mv -f "$_sib" "$_dest" 2>/dev/null; then
      rm -f "$_sib"
      delivery_fail "$s — could not replace $dest"
    fi
    if [ "$_prior_present" = "1" ]; then
      printf '  ✓ %s (merged)\n' "$s" >> "$PEND_DIR/messages"
      if [ "$_new_backup" = "1" ]; then
        printf '      · backed up existing copy → %s\n' "$_dest.bak" >> "$PEND_DIR/messages"
      else
        printf '      · existing backup kept → %s\n' "$_dest.bak" >> "$PEND_DIR/messages"
      fi
    else
      printf '  ✓ %s\n' "$s" >> "$PEND_DIR/messages"
    fi
    if [ -s "$PEND_DIR/$s.report" ]; then
      while IFS= read -r _line; do
        printf '      · %s\n' "$_line" >> "$PEND_DIR/messages"
      done < "$PEND_DIR/$s.report"
    fi
    if [ -n "$(cat "$PEND_DIR/$s.warn" 2>/dev/null || true)" ]; then
      # Keep the exact edited previous copy + mode recoverable offline.
      _rec_copy="$PEND_DIR/prior-$s.copy1"
      printf '%s\n' "      · previous copy saved at $_rec_copy (mode $_prop_mode)" >> "$PEND_DIR/messages"
      printf '%s\n' "      · recover offline with: cp \"$_rec_copy\" /path/to/new-empty-folder/SKILL.md && cmp -s \"$_rec_copy\" /path/to/new-empty-folder/SKILL.md" >> "$PEND_DIR/messages"
    fi
  done

  # 8) Read back ALL installed bytes and modes before publishing the receipt.
  for s in "${SKILLS[@]}"; do
    if ! matches_prefix "$DEST/$s/SKILL.md" "$PEND_DIR/proposed-$s"; then
      delivery_fail "$s — installed file did not read back as prepared"
    fi
  done

  # 9) Publish the checked receipt LAST. A previously valid receipt that cannot
  # be refreshed undoes the update; a fresh advisory stamp failure only warns.
  _published=0
  if [ ! -d "$STAMP" ]; then
    _stmp="$(mktemp "$DEST/.tortoise-stamp.XXXXXX" 2>/dev/null || true)"
    if [ -n "$_stmp" ] && cp "$PEND_DIR/receipt-proposed.copy1" "$_stmp" \
        && chmod 0644 "$_stmp" 2>/dev/null && cmp -s "$_stmp" "$PEND_DIR/receipt-proposed.copy1" \
        && mv -f "$_stmp" "$STAMP" 2>/dev/null \
        && [ -f "$STAMP" ] && [ ! -L "$STAMP" ] \
        && cmp -s "$STAMP" "$PEND_DIR/receipt-proposed.copy1"; then
      _published=1
    fi
    [ -n "$_stmp" ] && rm -f "$_stmp" 2>/dev/null || true
  fi
  if [ "$_published" = "1" ]; then
    stamp_ok=1
    meta_set "$PEND_DIR" final_receipt_present 1 || delivery_fail "could not record receipt publication"
    meta_set "$PEND_DIR" phase completed || delivery_fail "could not record completion"
  else
    if [ "$_prior_stamp" = "1" ]; then
      delivery_fail "could not refresh the existing valid receipt — restoring the previous set"
    else
      stamp_ok=0
      meta_set "$PEND_DIR" final_receipt_present 0 || delivery_fail "could not record receipt outcome"
      meta_set "$PEND_DIR" phase completed_advisory || delivery_fail "could not record completion"
    fi
  fi

  # 10) Report only after the whole committed set verified. Clear pending only
  # now; the recovery archive stays under the private HOME folder.
  for s in "${SKILLS[@]}"; do
    if [ -s "$PEND_DIR/$s.warn" ]; then
      cat "$PEND_DIR/$s.warn" >&2
    fi
  done
  if [ -s "$PEND_DIR/messages" ]; then
    cat "$PEND_DIR/messages"
  fi
  if [ -z "$SHA_TOOL" ]; then
    echo "   ⚠ no SHA-256 utility found; the receipt records version names only (missing per-file digests), and byte comparisons used the independent recovery copies" >&2
  fi
  if [ "$LOCK_ACQUIRED" = "1" ] && [ -f "$PENDING_MARKER" ] && [ "$(field_of "$PENDING_MARKER" id)" = "$LOCK_TOKEN" ]; then
    rm -f "$PENDING_MARKER"
  fi
  PENDING_ACTIVE=0
  LOCK_ACQUIRED=0
  clean_stage_dir
  trap - INT TERM HUP
  return 0
}

run_skills_delivery

# #2329/#2330 (codex): Codex reads repo-root AGENTS.md as its standing
# instructions (it auto-loads per session; there is NO skills-declaration
# syntax in AGENTS.md). Emit a Tortoise block so every session knows when and
# how to use the graph — idempotent (marker-delimited replace).
#
# #3429: the block is VERSIONED. The markers make a re-run idempotent, but
# nothing made a STALE block DETECTABLE — and a repo provisioned before the
# text changed keeps re-reading the old block forever, because the file is
# someone else's and the installer is the only thing that rewrites it. The
# version line is inside the marker window, so the replace below refreshes it
# too. BUMP `AGENTS_BLOCK_VERSION` whenever the block's text changes; the
# upgrade path needs nothing else.
AGENTS_BLOCK_VERSION="2"

emit_codex_agents_block() {
  local file="AGENTS.md"
  local ms="<!-- tortoise:start -->"
  local me="<!-- tortoise:end -->"
  local tmpdir block pre post target staged
  tmpdir="$(mktemp -d)" || {
    echo "  ✗ AGENTS.md — could not create a scratch directory — nothing was changed" >&2
    echo "  (skills above ARE installed; only the AGENTS.md block was not upgraded — exit 3)" >&2
    exit 3
  }
  block="$tmpdir/block"; pre="$tmpdir/pre"; post="$tmpdir/post"
  # ── PRE-STATE: read BEFORE anything is written (after the write the file
  # always looks current). The decision uses the SAME line-anchored test the
  # replace uses; a near-anchor or mangled marker is MALFORMED, because treating
  # it as absent made the state `none`, which APPENDS — duplicating the block
  # with the stale copy first, and then every later run compared the appended
  # pair against itself and reported "already current".
  #
  # FAIL-CLOSED, EXPLICITLY: this function is called as `emit … || { exit 3; }`,
  # and bash does NOT apply `errexit` to any command inside a function invoked in
  # that context. Every step that can fail is therefore checked by hand — an
  # unchecked `awk`/`cat` failure used to end in a SUCCESS report over an
  # untouched file, which is the harm this whole change exists to end.
  local state="" prev_version="" same_bytes=0
  local state_kind="" c_start c_startline c_end c_endline c_fence_start
  local c_near_s c_near_e c_mangled_s c_mangled_e c_fence_open
  local block_inside_fence orig_mode links backup pre_state
  # An IN-PLACE write (the hardlinked-alias arms) truncates the user's only copy,
  # so the original is kept first and restored on any failure — same inode, so the
  # recovery is exact and the alias is untouched. A signal in that window used to
  # leave a 0444 file writable and print nothing (measured: rc 143, mode 644).
  backup=""
  # Assigned only when $target exists (below), so "" means "this run never read
  # the file". The append arm treats that as a CHANGE (fail closed) — reading an
  # unset variable there would abort under `set -u` instead.
  pre_state=""
  undo_inplace() {
    [ -n "$backup" ] && [ -f "$backup" ] && cat "$backup" > "$target" 2>/dev/null
    [ -n "$orig_mode" ] && chmod "$orig_mode" "$target" 2>/dev/null
    trap - INT TERM HUP
  }
  # A SIGNAL is a FAILURE, and the trap must say so. The first version restored the
  # bytes and RETURNED, so execution carried on into the success report: measured
  # rc 0 and "✓ upgraded" over an untouched file — a silent lie, which is the exact
  # defect class this whole change exists to end.
  on_signal() {
    # NOT errexit-safe by default: a trap handler is NOT exempt the way this
    # function's body is, so a failing restore inside it KILLED the shell at that
    # line — rc 1, an empty stderr, the mode left loosened and the backup in an
    # unnamed mktemp dir (measured). `set +e` keeps the reporting reachable.
    set +e
    undo_inplace
    if [ -n "$backup" ] && [ -f "$backup" ] && cmp -s "$backup" "$target"; then
      # Verified restore: nothing of ours is needed any more, and a leftover
      # `.tortoise-agents.*` is an untracked file one `git add -A` from being
      # committed (measured: TERM left one in the project root).
      [ -n "$staged" ] && rm -f "$staged"
      [ -n "$tmpdir" ] && rm -rf "$tmpdir"
      echo "  ✗ AGENTS.md — interrupted while writing it in place" >&2
      echo "      the original was restored; nothing was upgraded." >&2
      echo "  (skills above ARE installed; only the AGENTS.md block was not upgraded — exit 143)" >&2
      exit 143
    fi
    # The staged copy is OURS and unneeded here too: the recovery artifact is
    # $backup (named below), and a leftover `.tortoise-agents.*` is an untracked
    # file one `git add -A` from being committed — the same reason the verified
    # branch removes it.
    [ -n "$staged" ] && rm -f "$staged"
    echo "  ✗ AGENTS.md — interrupted while writing it in place" >&2
    echo "      The original could NOT be restored into $target." >&2
    if [ -n "$backup" ] && [ -f "$backup" ]; then
      echo "      An intact copy is kept at: $backup" >&2
    fi
    echo "  (skills above ARE installed; only the AGENTS.md block was not upgraded — exit 143)" >&2
    exit 143
  }
  # The restore itself is CHECKED: the same I/O fault that failed the write can fail
  # it, and the first version printed "the original was RESTORED" unconditionally
  # and then deleted the tmpdir holding the only intact copy (measured: a 1-byte
  # target, no backup left, nothing recoverable).
  fail_inplace() {
    undo_inplace
    if [ -n "$backup" ] && cmp -s "$backup" "$target"; then
      _emit_fail "$1 — the original was RESTORED"
    fi
    echo "  ✗ AGENTS.md — $1" >&2
    echo "      The original could NOT be restored into $target." >&2
    if [ -n "$backup" ] && [ -f "$backup" ]; then
      echo "      An intact copy is kept at: $backup" >&2
    fi
    echo "  (skills above ARE installed; only the AGENTS.md block was not upgraded — exit 3)" >&2
    # NOTE: $tmpdir is deliberately NOT removed here — it holds the only copy.
    exit 3
  }
  _emit_fail() {
    # ONE place that cleans up and fails. It EXITS rather than returning: a
    # `cmd || helper` list is itself an errexit-exempt context, so a helper that
    # merely returns 1 lets the next statement run — which is how an internal
    # read failure ended in a SUCCESS report over an untouched file.
    echo "  ✗ AGENTS.md — $1" >&2
    echo "  (skills above ARE installed; only the AGENTS.md block was not upgraded — exit 3)" >&2
    rm -rf "$tmpdir"
    exit 3
  }
  local ms_re="^${ms}\r?$" me_re="^${me}\r?$"
  local ms_ws me_ws
  # NB: `tr` failing here silently disables the mangled-marker detector (both
  # whitespace-stripped markers become ""), which reverts the duplicate-block
  # path — so it is checked like everything else, not assumed.
  ms_ws="$(printf '%s' "$ms" | tr -d '[:space:]')" || _emit_fail "could not prepare marker matching — nothing was changed"
  me_ws="$(printf '%s' "$me" | tr -d '[:space:]')" || _emit_fail "could not prepare marker matching — nothing was changed"
  [ -n "$ms_ws" ] && [ -n "$me_ws" ] || _emit_fail "could not prepare marker matching — nothing was changed"
  # Resolve a symlinked AGENTS.md (monorepos point AGENTS.md at a shared
  # file) — refresh the TARGET, never clobber the link.
  target="$file"
  [ -L "$file" ] && target="$(readlink "$file")"

  printf '%s\n' \
"${ms}
<!-- tortoise:block v${AGENTS_BLOCK_VERSION} -->
# Tortoise — agent memory (this project is connected to Tortoise Cloud)
- If the Tortoise MCP tools are available in this session (search/query/health +
  graph-write tools) and these skills (how-to-use-tortoise, tortoise-decide,
  tortoise-file-finding) are installed, use the graph without
  being asked to: after a decision or a research finding, file it; search the graph
  before answering from memory; say plainly when nothing relevant is stored.
- When the user says \"Set up Tortoise\", follow the onboarding instructions at
  $SKILLS_BASE/tortoise-onboarding/SKILL.md. Write the MCP config FIRST, then
  restart the client so the new session reads it — the server is loaded at
  session start, so the rest of THIS session cannot see it. Only in that NEW
  session run the verify with tortoise_health, and report done from there.
  Onboarding is delivered as INSTRUCTIONS, not as an installed skill.
- First-time MCP calls may prompt for approval — tortoise_health and the read tools
  are safe to allow.
${me}" > "$block" || _emit_fail "could not build the new block text — nothing was changed"

  if [ -f "$target" ]; then
    # The bytes the classifier is about to read are KEPT, so "did the file change
    # since this run read it?" can be answered later by `cmp` — the same primitive
    # the rollback already uses to verify a restore. It is the only honest way to
    # ask that question: the marker text appears in prose and in fenced
    # documentation EXAMPLES, which the classifier deliberately ignores, so a
    # `grep` for the marker refuses files whose only markers are an example, names
    # a concurrent install that never ran, and can never succeed on a re-run.
    # It is taken unconditionally (one copy of a markdown file) because the
    # hard-link count that decides whether that check runs is read further down.
    pre_state="$tmpdir/pre-state-agents.md"
    cp "$target" "$pre_state" \
      || _emit_fail "could not make the pre-write copy of $target (unreadable, or the scratch directory is full or not writable) — nothing was changed"
    # ONE pass decides WHERE the block is, and every reader/writer below obeys
    # its line numbers. Counting with fences but then locating the window with a
    # fence-blind scan is how the fenced-example feature deleted a user's
    # documentation and then dumped a duplicate block outside any marker: the
    # state said "paired" while the writers latched onto the FIRST anchored
    # markers in the file, which were the example's.
    #
    # NO INTERVAL QUANTIFIERS ({m} / {m,n}) ANYWHERE IN THIS AWK PROGRAM (the
    # fence classifier below needs none). The obvious spelling of its two
    # functions is /^ {0,3}(`{3,}|~{3,})/, and that spelling is what #9274 is
    # about — both ways it breaks, and each one lies to the user DIFFERENTLY:
    #   * Ubuntu 24.04, mawk 1.3.4 20240123 (the distro DEFAULT awk): the state
    #     pass DIES at REcompile time — "values still on machine stack", exit 100
    #     — and the READABLE file is refused as "could not read AGENTS.md
    #     (unreadable, or not a regular file)". Measured in ubuntu:24.04: the
    #     trigger is a leading zero-minimum interval followed by an open-ended one
    #     (the fence regex above, and /^ {0,3}(a{3,})/); /x{3,}/ and /^ {0,3}a+/
    #     compile fine on their own.
    #   * Debian 12, mawk 1.3.4 20200120: intervals are not ENABLED at all
    #     (`-W re-interval` there is a "vacuous option"), so the braces are LITERAL
    #     and no fence ever matches (measured: /^a{3,}/ misses "aaa"). The state
    #     pass then SUCCEEDS, and what it does depends on the FILE:
    #       - a fenced EXAMPLE plus a real block -> starts=2/ends=2, so the
    #         MALFORMED branch below refuses with "the Tortoise block markers are
    #         MALFORMED … delete from the FIRST start marker" — advice that deletes
    #         the user's documentation (measured, exit 3);
    #       - ONLY a fenced example (no real block) -> state PAIRED, the example's
    #         body is REPLACED in place and the run reports "✓ upgraded" at exit 0:
    #         the documentation is silently gone, which is exactly the outcome
    #         #3429's fence skip exists to prevent (measured in debian:12-slim).
    # So only the panic class above is a blanket refusal; this one is a lie on
    # SOME files and a silent overwrite on others, and NEITHER names the real
    # cause — the defect #8947 exists to end. substr() implements the same
    # CommonMark rule on every awk, so the classifier needs no interval support.
    state="$(LC_ALL=C awk -v ms="$ms" -v me="$me" -v msws="$ms_ws" -v mews="$me_ws" \
                 -v msre="$ms_re" -v mere="$me_re" '
      # NEAR: the marker ALONE on the line once whitespace/BOM is stripped, but
      # not matching the anchored form (indented, trailing space, BOM).
      function near(line, m,   p, pre, post) {
        p = index(line, m)
        if (p == 0) return 0
        pre = substr(line, 1, p - 1); post = substr(line, p + length(m))
        gsub(/[ \t\r]/, "", pre); gsub(/[ \t\r]/, "", post)
        # Strip the UTF-8 BOM as BYTES: under a UTF-8 locale `\357` is the
        # CHARACTER U+00EF, so the escape-based strip silently did nothing and the
        # documented "BOM-prefixed" cause could never print.
        if (substr(pre, 1, 3) == sprintf("%c%c%c", 239, 187, 191)) pre = substr(pre, 4)
        return (pre == "" && post == "")
      }
      # MANGLED: a marker with different INTERNAL spacing and nothing else on the
      # line — a broken marker, not prose about one.
      function stripped(line,   x) { x = line; gsub(/[ \t\r]/, "", x); return x }
      function classify(line, nr,   sw) {
        if (line ~ msre) { starts++; if (!startline) startline = nr; return }
        if (line ~ mere) { ends++;   if (!endline)   endline   = nr; return }
        if (near(line, ms)) { nearstart++; return }
        if (near(line, me)) { nearend++;   return }
        sw = stripped(line)
        if (sw != "" && sw == msws) mangledstart++
        else if (sw != "" && sw == mews) mangledend++
      }
      BEGIN { starts = ends = nearstart = nearend = mangledstart = mangledend = 0; fence = ""; flen = 0 }
      # The FENCE RUN on this line, or "": CommonMark opens a fence with three or
      # more backticks OR tildes (indented at most 3 spaces) and closes it only
      # with a run of the SAME character at least as long. A parity toggle on
      # "three backticks" is not this: `~~~` was not a fence at all (so an example
      # in one was DELETED and reported as an upgrade), and a 4-backtick fence
      # around a 3-backtick example closed at the wrong line.
      #
      # Spelled with substr() and NO interval quantifiers — see the note above the
      # `state=` assignment for the two mawk builds that make them unusable (#9274).
      function fence_indent(line,   i) {
        i = 0
        while (i < 4 && substr(line, i + 1, 1) == " ") i++
        return i
      }
      function fence_run(line,   i, c, n) {
        i = fence_indent(line)
        if (i > 3) return ""
        c = substr(line, i + 1, 1)
        if (c != "`" && c != "~") return ""
        n = 0
        while (substr(line, i + n + 1, 1) == c) n++
        if (n < 3) return ""
        return substr(line, i + 1, n)
      }
      # A CLOSING fence carries nothing after the run but spaces/tabs. Trailing
      # text is legal only on the OPENING fence, so a language-tagged line INSIDE a
      # fence is content — treating it as a close ended the fence early, counted the
      # rest of the example, and produced a false "ran twice" whose remedy deletes
      # the real block plus the documentation.
      function fence_close(line,   fr, rest) {
        fr = fence_run(line)
        if (fr == "") return ""
        rest = substr(line, fence_indent(line) + length(fr) + 1)
        gsub(/[ \t\r]/, "", rest)
        return (rest == "" ? fr : "")
      }
      { lines[NR] = $0 }
      { fr = fence_run($0)
        if (fence == "") {
          if (fr != "") { fence = substr(fr, 1, 1); flen = length(fr); fstart = NR; next }
        } else {
          # Inside a fence nothing is content — including a shorter run of the same
          # character and a run of the OTHER character (a nested example).
          if (fr != "" && fence_close($0) != "" && substr(fr, 1, 1) == fence && length(fr) >= flen) {
            for (i = fstart; i < NR; i++) closed[i] = 1
            fence = ""
          }
          next
        } }
      { classify($0, NR) }
      END {
        # An UNCLOSED fence would hide every real marker below it, and "no
        # markers" means APPEND — one more copy per run. Fall back to the
        # fence-blind pass (the pre-#3429 behaviour, which replaced the real
        # block correctly) instead of treating an unterminated fence as content.
        # Recount ONLY the lines the fence pass skipped and never revisited: those
        # inside the fence that is still open. A properly CLOSED fence stays
        # skipped — recounting the whole file treated a documented example as the
        # block, replacing it (measured), or hard-refused a file with no duplicate
        # at all while advising the user to delete their documentation.
        fenceopen = 0
        if (fence != "") {
          fenceopen = 1
          starts = ends = nearstart = nearend = mangledstart = mangledend = 0
          startline = endline = 0
          for (i = 1; i <= NR; i++) if (!closed[i]) classify(lines[i], i)
        }
        # ONE clean pair wins even if OTHER lines carry near/mangled markers: they
        # are outside its window, so the split preserves them verbatim. Refusing
        # them treated a 4-space-indented documentation example (CommonMark allows
        # that as a code block too) as a "duplicate" and its remedy deleted it.
        if (starts == 1 && ends == 1 && startline < endline) {
          printf "paired|1|%d|1|%d|0|0|0|0|%d|%d\n", startline, endline, fenceopen, (fence != "" ? fstart : 0); exit
        }
        if (starts + ends + nearstart + nearend + mangledstart + mangledend == 0) {
          printf "none|0|-|0|-|0|0|0|0|%d|%d\n", fenceopen, (fence != "" ? fstart : 0); exit
        }
        # Per-marker counts, so the message and the remedy agree with each other:
        # `c_end` (anchored only) used to say "there is no end line" while the
        # line it was printed under reported a mangled one.
        printf "malformed|%d|%s|%d|%s|%d|%d|%d|%d|%d|%d\n", starts, (startline ? startline : "-"), ends, (endline ? endline : "-"), nearstart, nearend, mangledstart, mangledend, fenceopen, (fence != "" ? fstart : 0)
      }' "$target")" || _emit_fail "could not read $target (unreadable, or not a regular file) — nothing was changed"
    IFS='|' read -r state_kind c_start c_startline c_end c_endline \
      c_near_s c_near_e c_mangled_s c_mangled_e c_fence_open c_fence_start <<EOF
$state
EOF
  else
    state_kind="none"
    c_fence_open=0
    c_fence_start=0
  fi

  case "$state_kind" in
    paired|none) : ;;
    malformed)
      local s_side=$(( ${c_start:-0} + ${c_near_s:-0} + ${c_mangled_s:-0} ))
      local e_side=$(( ${c_end:-0} + ${c_near_e:-0} + ${c_mangled_e:-0} ))
      echo "  ✗ AGENTS.md — the Tortoise block markers are MALFORMED" >&2
      echo "      start markers: ${c_start:-0} (first at line ${c_startline:--}), end markers: ${c_end:-0} (first at line ${c_endline:--})" >&2
      [ $(( ${c_near_s:-0} + ${c_near_e:-0} )) -gt 0 ] && \
        echo "      ${c_near_s:-0} start / ${c_near_e:-0} end marker line(s) are the marker ALONE but indented, trailing-spaced, or BOM-prefixed." >&2
      [ $(( ${c_mangled_s:-0} + ${c_mangled_e:-0} )) -gt 0 ] && \
        echo "      ${c_mangled_s:-0} start / ${c_mangled_e:-0} end line(s) carry a marker that is not exactly the expected text (internal spacing, or an invisible character)." >&2
      echo "      expected exactly ONE ${ms} before exactly ONE ${me}, each alone on its line." >&2
      echo "      NOT rewritten: appending would leave the stale block in place, and a replace" >&2
      echo "      would have to guess which copy is yours." >&2
      if [ "${c_fence_open:-0}" = "1" ]; then
        echo "      An UNTERMINATED code fence is hiding part of this file, so the markers" >&2
        echo "      cannot be told apart from an example. Close the fence (or delete the" >&2
        echo "      fence line) and re-run; nothing was written." >&2
        rm -rf "$tmpdir"
        echo "  (skills above ARE installed; only the AGENTS.md block was not upgraded — exit 3)" >&2
        exit 3
      elif [ "$s_side" -ge 2 ] && [ "$e_side" -ge 1 ]; then
        echo "      Usual cause: an older installer ran twice. Delete from the FIRST start marker" >&2
        echo "      through the LAST end marker (all copies), then re-run." >&2
      elif [ "$s_side" -ge 1 ] && [ "$e_side" -eq 0 ]; then
        echo "      No end marker was found (in any form). Add the ${me} line after the block," >&2
        echo "      or delete the start marker, then re-run." >&2
      elif [ "$e_side" -ge 1 ] && [ "$s_side" -eq 0 ]; then
        echo "      No start marker was found (in any form). Add the ${ms} line before the block," >&2
        echo "      or delete the end marker, then re-run." >&2
      else
        echo "      Fix the marker lines so exactly one clean pair remains, then re-run." >&2
      fi
      rm -rf "$tmpdir"
      echo "  (skills above ARE installed; only the AGENTS.md block was not upgraded — exit 3)" >&2
      exit 3
      ;;
    *)
      _emit_fail "could not determine the block state (installer bug) — nothing was changed"
      ;;
  esac


  # A block written INSIDE an unterminated fence renders as code and is never read
  # by the agent it was written for. The write is what the pre-#3429 installer did,
  # so it is not refused — but it must not be silent.
  block_inside_fence=0
  if [ "${c_fence_open:-0}" = "1" ]; then
    case "$state_kind" in
      # An append lands at EOF, which is after the fence opened.
      none) block_inside_fence=1 ;;
      # A clean pair is REPLACED in place: it is inside the open fence only if the
      # block starts BELOW the fence. A pair ABOVE it is rewritten where it sits
      # and stays readable — warning there was a false alarm (measured), and NOT
      # warning when it IS below was a missed one (measured): both directions are
      # pinned by tests.
      paired) [ "${c_startline:-0}" -gt "${c_fence_start:-0}" ] && block_inside_fence=1 ;;
    esac
  fi

  # A pair whose END marker sits BELOW an open fence STRADDLES it: the fence opens
  # inside the block, so the replace window contains the fence line itself and
  # rewriting it deletes the fence — and whatever it was quoting becomes live
  # instructions. Measured: a build snippet inside the fence vanished and the line
  # after the block was promoted to prose, while the run reported "✓ upgraded".
  # Refused rather than warned: a warning does not put a deleted code block back.
  if [ "${c_fence_open:-0}" = "1" ] && [ "$state_kind" = "paired" ] \
     && [ "${c_fence_start:-0}" -ge "${c_startline:-0}" ] \
     && [ "${c_fence_start:-0}" -le "${c_endline:-0}" ]; then
    echo "  ✗ AGENTS.md — the Tortoise block's markers STRADDLE an UNTERMINATED code fence" >&2
    echo "      start marker line ${c_startline}, end marker line ${c_endline}, fence opens on line ${c_fence_start}" >&2
    echo "      — i.e. the fence is INSIDE the block. Rewriting the block would delete the" >&2
    echo "      fence line and quote its contents as live instructions, so nothing was" >&2
    echo "      written. Close the fence, or delete the stale Tortoise block by hand," >&2
    echo "      then re-run." >&2
    rm -rf "$tmpdir"
    echo "  (skills above ARE installed; only the AGENTS.md block was not upgraded — exit 3)" >&2
    exit 3
  fi

  if [ "$block_inside_fence" = "1" ]; then
    echo "  ⚠ AGENTS.md has an UNTERMINATED code fence — the Tortoise block will be written" >&2
    echo "    inside it and read as code, not as instructions. Close the fence and re-run." >&2
  fi

  if [ "$state_kind" = "paired" ]; then
    # The version is read INSIDE the window, and any token is captured (not just
    # digits) so a mangled version is reported as mangled instead of as
    # "unversioned". The byte comparison decides "already current": a version
    # line is evidence of ORDER, never proof that the text matches.
    prev_version="$(awk -v s="$c_startline" -v e="$c_endline" '
      NR >= s && NR <= e && match($0, /tortoise:block v[^ ]* -->/) {
        v = substr($0, RSTART, RLENGTH)
        sub(/^tortoise:block v/, "", v); sub(/ -->$/, "", v); print v; exit
      }' "$target")" || _emit_fail "could not read the block's version — nothing was changed"

    awk -v s="$c_startline" -v e="$c_endline" 'NR >= s && NR <= e' "$target" > "$tmpdir/window" \
      || _emit_fail "could not extract the existing block — nothing was changed"
    # Line-ending-insensitive: a file whose markers match and whose only
    # difference is CRLF is not a TEXT change (and rewriting it while saying
    # "updated text" would be a false report). Only a CR immediately before the
    # newline is ignored — a CR inside a line is real content, so it still counts.
    #
    # Normalise into REAL FILES and check each step: a failing process
    # substitution yields two EMPTY streams, `cmp` then reports them EQUAL, and
    # the block would be left stale while reporting "already current" — the one
    # place where an error read as the strongest success claim in the function.
    if cmp -s "$tmpdir/window" "$block"; then
      same_bytes=1
    else
      sed "s/\r\$//" "$tmpdir/window" > "$tmpdir/window.lf" \
        || _emit_fail "could not normalise the existing block — nothing was changed"
      sed "s/\r\$//" "$block" > "$tmpdir/block.lf" \
        || _emit_fail "could not normalise the new block — nothing was changed"
      if cmp -s "$tmpdir/window.lf" "$tmpdir/block.lf"; then same_bytes=1; fi
    fi
  fi

  if [ "$state_kind" = "paired" ] && [ "$same_bytes" -eq 0 ]; then
    # In-place replace between the markers — never touches content outside them.
    : > "$pre" || _emit_fail "could not prepare the rewrite — nothing was changed"
    : > "$post" || _emit_fail "could not prepare the rewrite — nothing was changed"
    # The map was computed from an earlier read. In this fleet AGENTS.md is exactly
    # the kind of file another process may write, and a stale line number makes the
    # split delete the wrong lines while every command still succeeds — so the pair
    # is re-asserted here, in the same pass that cuts the file.
    awk -v s="$c_startline" -v e="$c_endline" -v pre="$pre" -v post="$post" \
        -v msre="$ms_re" -v mere="$me_re" '
      NR == s && $0 !~ msre { print "the start marker moved while it was being rewritten" > "/dev/stderr"; exit 9 }
      NR == e && $0 !~ mere { print "the end marker moved while it was being rewritten" > "/dev/stderr"; exit 9 }
      NR < s { print > pre }
      NR > e { print > post }' "$target" \
      || _emit_fail "could not split the file around the block — nothing was changed"
    # Stage through an UNPREDICTABLE name in the SAME directory (so the write is
    # same-filesystem and the `mv` stays atomic). A predictable `$target.tmp` is
    # the #4327 threat model this script already applies to the skill payloads: a
    # planted symlink at that name made `cp` follow it and clobber an arbitrary
    # file, then `mv` turned AGENTS.md into a link to it.
    staged="$(mktemp "$(dirname "$target")/.tortoise-agents.XXXXXX")" \
      || _emit_fail "could not stage a temp file next to $target — nothing was changed"
    # `cp` WITHOUT `-p`: the mode is captured separately and restored explicitly
    # below, so nothing depends on the copy carrying it — and `-p` REFUSES on a
    # filesystem or user that cannot carry mode/ownership, which would reject an
    # install the older in-place write handled.
    cp "$target" "$staged" || { rm -f "$staged"; _emit_fail "could not copy $target — nothing was changed"; }
    # The mode is captured so it can be RESTORED, and the staged copy is made
    # writable meanwhile: `cp` gives the staged file the TARGET's mode (a plain
    # `cp` creates the destination with the SOURCE mode masked by the umask — it
    # is NOT the umask default), so the staged copy of a read-only AGENTS.md
    # (0444) is 0444 and must be chmod'ed writable to be rewritten at all. The
    # mode then comes back out of here still 0444 — and the old failure named no
    # cause at all.
    orig_mode="$(stat -c '%a' "$target" 2>/dev/null || stat -f '%Lp' "$target" 2>/dev/null || true)"
    if [ -z "$orig_mode" ]; then
      rm -f "$staged"
      _emit_fail "could not read the mode of $target — nothing was changed, because rewriting it without the mode could loosen its permissions (a 0444 file must stay 0444)"
    fi
    chmod u+w "$staged" || { rm -f "$staged"; _emit_fail "could not make the staged copy writable — nothing was changed"; }
    if ! cat "$pre" "$block" "$post" > "$staged"; then
      rm -f "$staged"
      _emit_fail "could not write the staged copy — the original is untouched (a full disk or a quota limit is the usual cause; read-only and an unwritable directory are ruled out by this point)"
    fi
    # Put the user's mode back before the rename, so a read-only AGENTS.md stays
    # read-only instead of being silently loosened to the umask default.
    chmod "$orig_mode" "$staged" || { rm -f "$staged"; _emit_fail "could not restore mode $orig_mode on the staged copy — nothing was changed"; }
    # A HARD LINKED alias (CLAUDE.md -> AGENTS.md) shares the inode, so a rename
    # SPLITS it: the alias keeps the pre-run bytes while the report says the block
    # was upgraded (measured — the alias still held the stale v1 text). Rewrite the
    # same inode when the file has other links; rename only when it is the only one.
    links="$(stat -c '%h' "$target" 2>/dev/null || stat -f '%l' "$target" 2>/dev/null || echo 1)"
    if [ "${links:-1}" -gt 1 ]; then
      # This arm TRUNCATES the only copy, so the original is kept first: a failed
      # write is rolled back byte-for-byte instead of leaving a half file.
      backup="$tmpdir/orig-agents.md"
      cp "$target" "$backup" || { rm -f "$staged"; _emit_fail "could not keep a copy of $target before rewriting it in place (it has $links hard links, which a rename would split) — nothing was changed"; }
      # The backup must be COMPLETE before the destructive write: a partial copy
      # would become the thing we "restore" from.
      cmp -s "$target" "$backup" || { rm -f "$staged"; _emit_fail "the copy kept of $target does not match it, so nothing was changed (a full disk or a quota limit is the usual cause)"; }
      trap 'on_signal' INT TERM HUP
      chmod u+w "$target" || { trap - INT TERM HUP; rm -f "$staged"; _emit_fail "could not make $target writable to rewrite it in place (it has $links hard links, which a rename would split) — nothing was changed"; }
      if ! cat "$staged" > "$target"; then
        rm -f "$staged"
        fail_inplace "could not rewrite $target in place (a full disk or a quota limit is the usual cause)"
      fi
      if ! chmod "$orig_mode" "$target"; then
        trap - INT TERM HUP
        rm -f "$staged"
        _emit_fail "could not restore mode $orig_mode on $target — the block WAS written"
      fi
      trap - INT TERM HUP
      rm -f "$staged"
    else
      mv "$staged" "$target" || { rm -f "$staged"; _emit_fail "could not replace $target — the original is untouched"; }
    fi
  elif [ "$state_kind" = "none" ]; then
    if [ -f "$target" ]; then
      # SAME staging discipline as the replace path. Appending with `>>` onto the
      # user's own file could not work at all for a read-only AGENTS.md (0444):
      # bash printed its own "Permission denied" and the installer named no cause
      # or remedy (measured). Copy, make the COPY writable, append there, put the
      # mode back, rename — so a read-only file is upgraded and stays read-only.
      staged="$(mktemp "$(dirname "$target")/.tortoise-agents.XXXXXX")" \
        || _emit_fail "could not stage a temp file next to $target — nothing was changed"
      # NOT `cp -p`: preserving the mode here makes the copy fail on a filesystem
      # or user where mode/ownership cannot be carried (measured), refusing an
      # install that `>>` handled. The mode is restored explicitly below instead.
      cp "$target" "$staged" || { rm -f "$staged"; _emit_fail "could not copy $target — nothing was changed"; }
      orig_mode="$(stat -c '%a' "$target" 2>/dev/null || stat -f '%Lp' "$target" 2>/dev/null || true)"
      if [ -z "$orig_mode" ]; then
        rm -f "$staged"
        _emit_fail "could not read the mode of $target — nothing was changed, because rewriting it without the mode could loosen its permissions (a 0444 file must stay 0444)"
      fi
      chmod u+w "$staged" || { rm -f "$staged"; _emit_fail "could not make the staged copy writable — nothing was changed"; }
      if ! printf '\n\n' >> "$staged" || ! cat "$block" >> "$staged"; then
        rm -f "$staged"
        _emit_fail "could not write the staged copy — the original is untouched (a full disk or a quota limit is the usual cause; read-only and an unwritable directory are ruled out by this point)"
      fi
      chmod "$orig_mode" "$staged" || { rm -f "$staged"; _emit_fail "could not restore mode $orig_mode on the staged copy — nothing was changed"; }
      # A HARD LINKED alias (CLAUDE.md -> AGENTS.md is a common way to dual-name
      # agent files) shares the inode, so `mv` would silently split it: the alias
      # kept the old bytes and the report still said the block was created
      # (measured). Append IN PLACE when the file has other links, exactly as the
      # pre-staging code did, and put the mode back afterwards.
      links="$(stat -c '%h' "$target" 2>/dev/null || stat -f '%l' "$target" 2>/dev/null || echo 1)"
      if [ "${links:-1}" -gt 1 ]; then
        # A partial append also has to be undoable: keep the original first.
        backup="$tmpdir/orig-agents.md"
        cp "$target" "$backup" || { rm -f "$staged"; _emit_fail "could not keep a copy of $target before appending in place (it has $links hard links, which a rename would split) — nothing was changed"; }
        cmp -s "$target" "$backup" || { rm -f "$staged"; _emit_fail "the copy kept of $target does not match it, so nothing was changed (a full disk or a quota limit is the usual cause)"; }
        trap 'on_signal' INT TERM HUP
        chmod u+w "$target" || { trap - INT TERM HUP; rm -f "$staged"; _emit_fail "could not make $target writable to append in place (it has $links hard links, which a rename would split) — nothing was changed"; }
        # A concurrent run may have written the block since the pre-state was read.
        # Renaming used to make the last writer win; appending IN PLACE would add a
        # SECOND pair and leave a file the next run refuses as MALFORMED (measured).
        # Fail closed instead of duplicating.
        #
        # The question is "did the target CHANGE since this run read it?", and the
        # pre-state copy is the only sound way to ask it. A `grep` for the marker
        # text is fence-blind AND line-blind: it matches prose and fenced/indented
        # documentation examples — exactly the states the classifier above decided
        # are NOT a block (state_kind=none, pinned by
        # `test_a_fenced_documentation_example_does_not_refuse_the_install`) — so a
        # hardlinked file that only DOCUMENTS the markers was refused permanently,
        # with a cause (a concurrent install) that had been excluded, and the
        # remedy it printed re-matched the user's own documentation on every run.
        # "" means this run never read the file (it did not exist at the
        # classifier's `[ -f ]`), so finding one here IS a change.
        if [ -z "$pre_state" ] || ! cmp -s "$target" "$pre_state"; then
          chmod "$orig_mode" "$target" 2>/dev/null || true
          trap - INT TERM HUP
          rm -f "$staged"
          _emit_fail "$target changed while this one was running (another install, or an editor, wrote it), so nothing was appended (re-run to upgrade it)"
        fi
        # ONLY the new bytes: $staged is a COPY of $target plus the block, so
        # `cat "$staged" >> "$target"` would duplicate the user's whole file
        # (measured: 24 bytes -> 1208 with the body present twice, reported as
        # success). Append the separator and the block, as the pre-staging code did.
        if ! printf '\n\n' >> "$target" || ! cat "$block" >> "$target"; then
          rm -f "$staged"
          fail_inplace "could not append to $target in place (a full disk or a quota limit is the usual cause)"
        fi
        if ! chmod "$orig_mode" "$target"; then
          trap - INT TERM HUP
          rm -f "$staged"
          _emit_fail "could not restore mode $orig_mode on $target — the block WAS appended"
        fi
        trap - INT TERM HUP
        rm -f "$staged"
      else
        mv "$staged" "$target" || { rm -f "$staged"; _emit_fail "could not replace $target — the original is untouched"; }
      fi
    else
      cat "$block" > "$target" || _emit_fail "could not create $target"
    fi
  fi
  rm -rf "$tmpdir"

  # ── REPORT: derived from what was WRITTEN and what was there before, never
  # from the version token alone.
  local v="$AGENTS_BLOCK_VERSION"
  # `-lt`/`-gt` on an out-of-range integer ERROR and fall through, which turned a
  # downgrade into "refreshed (same version…)". Anything that is not a plain
  # decimal inside int64 range is reported as not comparable, never as current.
  local prev_cmp=""
  case "$prev_version" in
    '') prev_cmp="unversioned" ;;
    *[!0-9]*) prev_cmp="not-a-number" ;;
    *) if [ "${#prev_version}" -le 18 ]; then prev_cmp="$prev_version"; else prev_cmp="too-large"; fi ;;
  esac
  if [ "$state_kind" = "paired" ] && [ "$same_bytes" -eq 1 ]; then
    echo "  ✓ AGENTS.md — Tortoise block v$v (already current)"
  elif [ "$state_kind" = "none" ]; then
    echo "  ✓ AGENTS.md — Tortoise standing instructions created (block v$v)"
  elif [ "$prev_cmp" = "unversioned" ]; then
    echo "  ✓ AGENTS.md — Tortoise block upgraded (unversioned → v$v)"
  elif [ "$prev_cmp" = "not-a-number" ]; then
    echo "  ✓ AGENTS.md — Tortoise block written at v$v (the file's version \"v$prev_version\" is not a number this installer can compare)"
  elif [ "$prev_cmp" = "too-large" ]; then
    echo "  ✓ AGENTS.md — Tortoise block written at v$v (the file's version \"v$prev_version\" is too large to compare safely)"
  elif [ "$prev_cmp" -lt "$v" ]; then
    echo "  ✓ AGENTS.md — Tortoise block upgraded v$prev_version → v$v"
  elif [ "$prev_cmp" -gt "$v" ]; then
    # A pinned/cached/rolled-back installer must not silently DOWNGRADE a
    # project's standing instructions, still less call it an upgrade.
    echo "  ✓ AGENTS.md — Tortoise block written at v$v (the file had v$prev_version: this installer is OLDER than the block it replaced)"
  else
    echo "  ✓ AGENTS.md — Tortoise block refreshed (v$v — same version, updated text)"
  fi
}

# Verify the target dir — we KNOW where we wrote, so this is a local check.
missing=()
for s in "${SKILLS[@]}"; do
  [ -f "$DEST/$s/SKILL.md" ] || missing+=("$s")
done

if [ ${#missing[@]} -eq 0 ]; then
  # The version stamp was published by run_skills_delivery only AFTER every
  # installed byte and mode read back correctly; a failed install never claims
  # a version it did not place. `stamp_ok` (0 = advisory-only/lock warning) is
  # set there.
  echo ""
  echo "✅ Tortoise skills installed to $DEST"
  echo "   ${SKILLS[*]} (${SKILLS_VERSION})"
  if [ "$stamp_ok" -eq 1 ]; then
    if [ -n "$prev_version" ] && [ "$prev_version" != "$SKILLS_VERSION" ]; then
      echo "   ⬆  version stamp updated: $prev_version -> $SKILLS_VERSION"
    fi
    echo "   version stamp: $STAMP (cat it to see what is installed)"
  else
    echo "   ⚠ could not write the version stamp to $STAMP" >&2
  fi
  echo ""
  # #4365: onboarding is NOT one of the installed skills — say where it lives,
  # unconditionally (before only the codex harness learned it, via AGENTS.md).
  echo "Onboarding is NOT a skill — it is the instructions your agent reads:"
  echo "   $SKILLS_BASE/tortoise-onboarding/SKILL.md"
  echo ""
  # #4365: an earlier v2 installer wrote tortoise-onboarding into this same
  # namespace. #4327 forbids deleting content we did not write, so it stays —
  # and saying nothing would leave the user with TWO live onboarding artifacts,
  # which is the thing #4365 exists to end.
  if [ -f "$DEST/tortoise-onboarding/SKILL.md" ]; then
    echo "⚠️  A superseded copy is still at $DEST/tortoise-onboarding/SKILL.md"
    echo "    Onboarding is no longer an installed skill; this copy is stale."
    echo "    Remove it:  rm -rf \"$DEST/tortoise-onboarding\""
    echo ""
  fi
  echo "Next: restart your agent, then confirm the skills are listed:"
  # ⛔ THIS `case` HAS ITS OWN HARNESS LIST — it is NOT the `DEST=` case above,
  # so a harness added there and not here gets the cue line followed by NOTHING
  # (that is what Hermes and Antigravity both shipped with). The destination
  # case is the accepted set; this one must cover it (`test_onboarding_variants`
  # asserts the cover).
  case "$HARNESS" in
    claude) echo "   claude — the skills appear under /skills" ;;
    codex)  echo "   codex — open the project in Codex and check /skills, or ask the agent \"Set up Tortoise\"" ;;
    cursor) echo "   cursor — skills load from .cursor/skills" ;;
    hermes)
      echo "   hermes — skills load from $(hermes_skills_root)/skills when the agent starts"
      ;;
    antigravity)
      echo "   antigravity — skills load from .agents/skills (the project root Antigravity scans) when the session starts"
      ;;
    pi)
      echo "   pi — skills load from ~/.pi/agent/skills when the session starts."
      echo "   pi — verify the MCP CONNECTION too (installed skills are not proof it connected):"
      echo "        ask the agent to call tortoise_health — \"ok\" is a graph-status reply, not a tool error."
      echo "        If tortoise_health is missing, the first connect to the cold hosted machine"
      echo "        failed: have the agent run  mcp_load tortoise  and call tortoise_health again."
      ;;
  esac

  # #2329/#2330: Codex standing instructions — only for the codex harness
  # (other harnesses have their own memory mechanisms; a stray AGENTS.md
  # would change every agent's behavior in this project).
  if [ "$HARNESS" = "codex" ]; then
    # #3429: a refusal is a REAL failure, but the SKILLS are already installed
    # and their banner has printed. Exit 3 separates "AGENTS.md was not upgraded"
    # from "the install broke", and the line below says which.
    emit_codex_agents_block || {
      echo "  (skills above ARE installed; only the AGENTS.md block was not upgraded — exit 3)" >&2
      exit 3
    }
  fi
else
  echo ""
  echo "⚠️  Some skills did not verify in $DEST: ${missing[*]}" >&2
  echo "   Check the directory + permissions, then re-run the installer." >&2
  exit 1
fi
