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
#   * The two reusable skills this script installs are AUTHORED in the public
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
#   (or codex | cursor | pi | hermes | antigravity | copilot | gemini |
#    windsurf | opencode | kiro | cline | kilocode)
#
# Idempotent: re-running updates the skills in place and refreshes the version
# stamp. A destination that already holds a file we did not write is backed up
# once and then MERGED — our payload becomes the file, foreign frontmatter keys
# and the foreign banner/trailer blocks are preserved, never silently dropped
# (#4327). Prints the verify step.
set -euo pipefail

SKILLS_VERSION="v4"   # bump when the skill set changes
SKILLS_BASE="https://app.premiselabs.co/skills"
# v4 (#17419): -tortoise-file-finding (retired — covered by how-to-use-tortoise / tortoise_ingest).
# v3 (#4365): -tortoise-onboarding. Onboarding is a one-time SETUP FLOW, not a
# reusable capability, so it is NOT installed into a harness's skills
# namespace — it is DELIVERED as instructions (the setup guide at
# https://premiselabs.co/setup.md, also printed by `tortoise init`)
# plus the per-harness MCP config the dashboard's universal command writes.
# This installer ships the two reusable capabilities only. v2 (#1998 W2) had
# added the 4th; it is also the one basename with no upstream counterpart, so
# it widened a flat, shared namespace this installer only MERGES into (#4327).
SKILLS=(how-to-use-tortoise tortoise-decide)

usage() {
  cat <<'HELP'
Usage: install-tortoise-skills.sh --harness claude|codex|cursor|pi|hermes|antigravity|copilot|gemini|windsurf|opencode|kiro|cline|kilocode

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
  copilot -> .github/skills (project) — GitHub Copilot CLI/VS Code documented
            project skills root (docs.github.com "Add agent skills")
  gemini  -> .gemini/skills (project) — Gemini CLI documented workspace root
            (docs/cli/skills.md; .agents/skills is also read)
  windsurf -> .devin/skills (project; .agents/skills and legacy
            .windsurf/skills are also read)
  opencode -> .opencode/skills (project)
  kiro    -> .kiro/skills (project)
  cline   -> .cline/skills (project; legacy .clinerules/skills also read)
  kilocode -> .kilo/skills (project; .agents/skills also read)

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
  echo "Usage: install-tortoise-skills.sh --harness claude|codex|cursor|pi|hermes|antigravity|copilot|gemini|windsurf|opencode|kiro|cline|kilocode" >&2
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
  # 2026-12 verified primary skills roots (website/setup.md):
  # Copilot `.github/skills`, Gemini `.gemini/skills`, Windsurf/Devin Local
  # `.devin/skills`, OpenCode `.opencode/skills`, Kiro `.kiro/skills`, Cline
  # `.cline/skills`, Kilo Code `.kilo/skills`.
  copilot) DEST=".github/skills" ;;
  gemini) DEST=".gemini/skills" ;;
  windsurf) DEST=".devin/skills" ;;
  opencode) DEST=".opencode/skills" ;;
  kiro) DEST=".kiro/skills" ;;
  cline) DEST=".cline/skills" ;;
  kilocode) DEST=".kilo/skills" ;;
  *) echo "Unknown harness: $HARNESS (expected claude|codex|cursor|pi|hermes|antigravity|copilot|gemini|windsurf|opencode|kiro|cline|kilocode)" >&2; exit 2 ;;
esac

echo "Installing Tortoise skills (${SKILLS_VERSION}) into: $DEST"
# Version stamp (#3): sidecar manifest; the bodies stay byte-identical.
STAMP="$DEST/.tortoise-skills-version"
# Ownership is derived from the receipt alone: a matching `source=` proves the
# files at $DEST are this installer's. It is re-read after recovery (an
# interrupted update parked the receipt, so the marker is the only durable
# proof). #16312: keep the two reads in ONE place.
read_ownership() {
  TARGET_OWNED=0
  if [ -f "$STAMP" ] && [ ! -L "$STAMP" ] && grep -q "^source=$SKILLS_BASE$" "$STAMP" 2>/dev/null; then TARGET_OWNED=1; fi
  prev_version=""
  if [ -f "$STAMP" ] && [ ! -L "$STAMP" ]; then prev_version="$(awk -F= '/^skills_version=/{print $2; exit}' "$STAMP" 2>/dev/null || true)"; fi
}
read_ownership
# Cross-platform digest (macOS shasum, GNU sha256sum; version-only when absent).
if command -v sha256sum >/dev/null 2>&1; then SHA_TOOL="sha256sum"
elif command -v shasum >/dev/null 2>&1; then SHA_TOOL="shasum"
else SHA_TOOL=""; fi
sha256_of() {
  local _o
  case "$SHA_TOOL" in
    sha256sum) _o="$(sha256sum "$1" 2>/dev/null)" || return 1 ;;
    shasum)    _o="$(shasum -a 256 "$1" 2>/dev/null)" || return 1 ;;
    *)         return 1 ;;
  esac
  printf '%s' "${_o%% *}"
}
sha_string() {
  local _o
  if [ "$SHA_TOOL" = "sha256sum" ]; then _o="$(printf '%s' "$1" | sha256sum)" || return 1
  elif [ "$SHA_TOOL" = "shasum" ]; then _o="$(printf '%s' "$1" | shasum -a 256)" || return 1
  else _o="$(printf '%s' "$1" | cksum)" || return 1; fi
  printf '%s' "${_o%% *}"
}
file_digest() {
  if [ -n "$SHA_TOOL" ]; then sha256_of "$1" 2>/dev/null || return 1
  else cksum < "$1" | awk '{print $1}' 2>/dev/null; fi
}
mode_of() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1" 2>/dev/null || true; }
nlink_of() { stat -c '%h' "$1" 2>/dev/null || stat -f '%l' "$1" 2>/dev/null || echo 1; }
inode_of() { stat -c '%i' "$1" 2>/dev/null || stat -f '%i' "$1" 2>/dev/null || true; }
uid_of() { stat -c '%u' "$1" 2>/dev/null || stat -f '%u' "$1" 2>/dev/null || true; }
is_uint() { case "$1" in ''|*[!0-9]*) return 1 ;; *) return 0 ;; esac; }
valid_mode() { case "$1" in [0-7][0-7][0-7]|[0-7][0-7][0-7][0-7]) return 0 ;; *) return 1 ;; esac; }
field_of() {
  local _f="$1" _k="$2" _key _val
  [ -f "$_f" ] || return 0
  while IFS='=' read -r _key _val; do
    if [ "$_key" = "$_k" ]; then printf '%s' "$_val"; return 0; fi
  done < "$_f"
  return 0
}
private_dir_ok() {
  local _m _u
  [ -d "$1" ] && [ ! -L "$1" ] || return 1
  _m="$(mode_of "$1")"; valid_mode "$_m" || return 1
  [ $((0$_m & 63)) -eq 0 ] && [ $((0$_m & 448)) -eq 448 ] || return 1
  _u="$(uid_of "$1")"
  [ -z "$_u" ] || [ "$_u" = "$(id -u)" ]
}
# ── Ownership / active-copy checks (before mkdir or curl) ─────────────────
own_fail() { echo "  ✗ $1" >&2; echo "      remedy: $2" >&2; exit 1; }
# Closed-stderr guard: a `>&2` write with fd 2 closed (`2>&-`) fails and, under
# `set -e`, aborts the run BEFORE rollback/marker/pending cleanup. Delivery-time
# diagnostics go through this so a closed fd 2 degrades to silence, not an abort.
emit_err() { printf '%s\n' "$*" >&2 2>/dev/null || true; }
check_path_links() {
  local _path="$1" _base _rest _acc _comp _par
  case "$_path" in
    "$HOME"/*) _base="$HOME"; _rest="${_path#"$HOME"/}" ;;
    /*) _base=""; _rest="$_path" ;;
    *) _base="$PWD"; _rest="$_path" ;;
  esac
  if [ -z "$_base" ]; then [ -L "$_path" ] && own_fail "linked destination: $_path" "replace the link with a real directory or remove it"; _par="$(dirname "$_path")"; [ -L "$_par" ] && own_fail "linked parent directory: $_par" "replace the link with a real directory"; return 0; fi
  _acc="$_base"
  while [ -n "$_rest" ]; do
    _rest="${_rest#/}"; _comp="${_rest%%/*}"; [ -n "$_comp" ] || break
    if [ "$_rest" = "$_comp" ]; then _rest=""; else _rest="${_rest#*/}"; fi
    _acc="$_acc/$_comp"
    [ -L "$_acc" ] && own_fail "linked path component: $_acc" "replace the link with a real directory (do not install through a link)"
    [ -e "$_acc" ] && [ ! -d "$_acc" ] && own_fail "path component is not a directory: $_acc" "fix the path or remove the file"
  done
  return 0
}
# Return-based path-link walk for delivery-time re-checks: the same component
# checks as `check_path_links`, but it RETURNS 1 instead of exiting — a
# delivery-time exit would strand a half-updated set without running
# `delivery_fail`/`recover_conflict`.
check_path_links_rc() {
  local _path="$1" _base _rest _acc _comp _par
  case "$_path" in
    "$HOME"/*) _base="$HOME"; _rest="${_path#"$HOME"/}" ;;
    /*) _base=""; _rest="$_path" ;;
    *) _base="$PWD"; _rest="$_path" ;;
  esac
  if [ -z "$_base" ]; then
    [ -L "$_path" ] && return 1
    _par="$(dirname "$_path")"; [ -L "$_par" ] && return 1
    return 0
  fi
  _acc="$_base"
  while [ -n "$_rest" ]; do
    _rest="${_rest#/}"; _comp="${_rest%%/*}"; [ -n "$_comp" ] || break
    if [ "$_rest" = "$_comp" ]; then _rest=""; else _rest="${_rest#*/}"; fi
    _acc="$_acc/$_comp"
    [ -L "$_acc" ] && return 1
    [ -e "$_acc" ] && [ ! -d "$_acc" ] && return 1
  done
  return 0
}
root_has_any() {
  local _rs
  for _rs in "${SKILLS[@]}"; do
    [ -e "$1/$_rs/SKILL.md" ] || [ -L "$1/$_rs/SKILL.md" ] || continue
    return 0
  done
  return 1
}
# Resolve a directory to its PHYSICAL path (following symlinks), or echo the
# argument unchanged when it does not exist / cannot be resolved. Used to
# compare a candidate root against $DEST without a false "competing copy"
# verdict when they are the SAME directory spelled differently (e.g. a project
# run from $HOME, where $DEST is ".claude/skills" and the candidate is
# "$HOME/.claude/skills").
phys_dir() {
  local _d="${1%/}"
  if [ -d "$_d" ]; then
    CDPATH='' cd -P -- "$_d" 2>/dev/null && pwd -P 2>/dev/null && return 0
  fi
  printf '%s' "$1"
}
check_competing_root() {
  if { [ -e "$1" ] || [ -L "$1" ]; } && root_has_any "$1" \
     && [ "$(phys_dir "$1")" != "$(phys_dir "$DEST")" ] \
     && { [ -z "$LEGACY_DEST" ] || [ "$(phys_dir "$1")" != "$(phys_dir "$LEGACY_DEST")" ]; }; then
    own_fail "competing Tortoise skills copy at $1 (this install targets $DEST)" \
      "keep one active copy — remove or reconcile $1 before installing"
  fi
}
# An interrupted update leaves a `state=pending` reservation marker AND skills
# in BOTH $DEST and $LEGACY_DEST (a migration parks the receipt, so $STAMP is
# absent and TARGET_OWNED reads 0). The competing-location rejections below must
# therefore yield to a recoverable pending update: the recovery restores the
# receipt, after which ownership is re-read. (#16312)
pending_recovery_marker() {
  [ -f "$DEST/.tortoise-skills.pending" ] && [ ! -L "$DEST/.tortoise-skills.pending" ] || return 1
  [ "$(field_of "$DEST/.tortoise-skills.pending" state)" = "pending" ] || return 1
}
LEGACY_DEST=""
case "$HARNESS" in
  codex) LEGACY_DEST=".codex/skills" ;;
  antigravity) LEGACY_DEST=".agent/skills" ;;
  windsurf) LEGACY_DEST=".windsurf/skills" ;;
  cline) LEGACY_DEST=".clinerules/skills" ;;
esac
check_path_links "$DEST"
[ -e "$DEST" ] && [ ! -d "$DEST" ] && own_fail "destination is not a directory: $DEST" "fix the path or remove the conflicting file"
if [ -f "$STAMP" ] && [ ! -L "$STAMP" ]; then
  _rec_src="$(field_of "$STAMP" source)"
  if [ -n "$_rec_src" ] && [ "$_rec_src" != "$SKILLS_BASE" ]; then
    own_fail "skills at $DEST are managed by another source: $_rec_src (receipt $STAMP)" \
      "update that installation through its manager, or remove it before using this installer"
  fi
fi
if [ "$HARNESS" = "pi" ] && { [ -e "$HOME/.pi/agent/skills-repos.yaml" ] || [ -L "$HOME/.pi/agent/skills-repos.yaml" ]; }; then
  own_fail "managed Pi profile at $HOME/.pi/agent/skills (owned by another manager)" \
    "update that profile through its manager, or remove the managed marker before using this installer"
fi
if [ -n "$LEGACY_DEST" ] && [ "$TARGET_OWNED" != "1" ] && ! pending_recovery_marker && root_has_any "$DEST" && root_has_any "$LEGACY_DEST"; then own_fail "competing skill locations: $DEST and $LEGACY_DEST" "keep one active copy — remove or reconcile one location before installing"; fi
for s in "${SKILLS[@]}"; do
  _dest="$DEST/$s/SKILL.md"
  [ -L "$DEST/$s" ] && own_fail "linked skill directory: $DEST/$s" "replace the link with a real directory"
  [ -L "$_dest" ] && own_fail "linked destination file: $_dest" "replace the link with a real file or remove it"
  [ -e "$_dest" ] && [ ! -f "$_dest" ] && own_fail "destination is not a regular file: $_dest" "move it aside or remove it before installing"
  [ -f "$_dest" ] && [ "$(nlink_of "$_dest")" != "1" ] && own_fail "hardlinked destination file: $_dest" "replace it with an independent copy before installing"
  if [ -n "$LEGACY_DEST" ]; then
    if [ -e "$LEGACY_DEST" ] || [ -L "$LEGACY_DEST" ]; then check_path_links "$LEGACY_DEST"; fi
    _lfile="$LEGACY_DEST/$s/SKILL.md"
    [ -L "$LEGACY_DEST/$s" ] && own_fail "linked legacy directory: $LEGACY_DEST/$s" "replace the link with a real directory"
    [ -L "$_lfile" ] && own_fail "linked legacy file: $_lfile" "replace the link with a real file"
    _tp=0; _lp=0
    if [ -e "$_dest" ] || [ -L "$_dest" ]; then _tp=1; fi
    if [ -e "$_lfile" ] || [ -L "$_lfile" ]; then _lp=1; fi
    if [ "$_tp" = 1 ] && [ "$_lp" = 1 ] && [ "$TARGET_OWNED" != "1" ] && ! pending_recovery_marker; then
      own_fail "competing skill locations: $_dest and $_lfile" \
        "keep one active copy — remove or reconcile one location before installing"
    fi
    if [ "$_lp" = 1 ]; then
      { [ ! -f "$_lfile" ] || [ "$(nlink_of "$_lfile")" != "1" ]; } && \
        own_fail "legacy copy is not a single regular file: $_lfile" "replace it with an independent regular file"
      grep -q "^name: $s$" "$_lfile" 2>/dev/null || \
        own_fail "legacy copy is not identifiable as $s: $_lfile" "review or move $_lfile aside before installing"
    fi
  fi
done
case "$HARNESS" in
  codex) check_competing_root "$HOME/.agents/skills"; check_competing_root "$HOME/.codex/skills" ;;
  claude) check_competing_root "$HOME/.claude/skills" ;;
  cursor) check_competing_root "$HOME/.cursor/skills" ;;
  pi)
    check_competing_root "$HOME/.agents/skills"
    check_competing_root "$PWD/.pi/skills"
    check_competing_root "$PWD/.agents/skills" ;;
  antigravity)
    check_competing_root "$HOME/.agents/skills"
    check_competing_root "$HOME/.gemini/config/skills" ;;
esac
mkdir -p "$DEST" || { echo "  ✗ could not create $DEST" >&2; exit 1; }
# ── Tool declarations (reviewed public ceiling; never new authority) ───────
approved_tools_for() {
  case "$1" in
    how-to-use-tortoise) printf '%s' "read write edit bash grep find" ;;
    tortoise-decide) printf '%s' "read write bash grep" ;;
    *) return 1 ;;
  esac
}
validate_payload_file() { # file skill
  awk -v want="$2" '
    { sub(/\r$/, "", $0) }
    NR == 1 { if ($0 !~ /^---[ \t]*$/) bad = 1; next }
    !closed {
      if ($0 ~ /^---[ \t]*$/) { closed = 1; next }
      if ($0 ~ /^name:/) { names++; if ($0 != "name: " want) badname = 1 }
      if ($0 ~ /^description:/) { val = $0; sub(/^description:/, "", val); gsub(/[ \t]/, "", val); if (val != "") hasdesc = 1 }
    }
    closed && $0 ~ /[^ \t]/ { hasbody = 1 }
    END { exit ((!bad && closed && names == 1 && !badname && hasdesc && hasbody) ? 0 : 1) }' "$1" 2>/dev/null
}
declaration_of() { # file -> sorted tools; rc 0 found, 1 none, 2 ambiguous/malformed
  awk '
    { sub(/\r$/, "", $0) }
    NR == 1 { if ($0 !~ /^---[ \t]*$/) badfm = 1; next }
    !closed && !badfm {
      if ($0 ~ /^---[ \t]*$/) { closed = 1; next }
      # #16312: mirror merge_skill_file — a blank line or a non-key line inside
      # `allowed-tools:` (an indented continuation, or an unindented `- tool`
      # list) is a multiline declaration this parser does not read; reject it
      # (exit 2) rather than silently dropping the continuation tokens. A blank
      # line does not end the value, so keep `in_allowed` across it.
      if ($0 ~ /^[ \t]*$/) next
      if (in_allowed && $0 !~ /^[A-Za-z0-9_.-]+:/) multiline = 1
      in_allowed = 0
      if ($0 ~ /^allowed-tools:/) { cnt++; val = $0; sub(/^allowed-tools:/, "", val); in_allowed = 1 }
    }
    END {
      if (badfm || !closed) exit 2
      if (multiline) exit 2
      if (cnt == 0) exit 1
      if (cnt > 1) exit 2
      allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_,./: -"
      gsub(/\t/, " ", val)
      for (i = 1; i <= length(val); i++) if (index(allowed, substr(val, i, 1)) == 0) exit 2
      gsub(/,/, " ", val)
      n = split(val, a, / /); m = 0
      for (i = 1; i <= n; i++) if (a[i] != "") { m++; tok[m] = a[i] }
      if (m == 0) exit 2
      for (i = 1; i <= m; i++) for (j = i + 1; j <= m; j++)
        if (tok[i] > tok[j]) { t = tok[i]; tok[i] = tok[j]; tok[j] = t }
      out = ""
      for (i = 1; i <= m; i++) {
        if (i > 1 && tok[i] == tok[i-1]) exit 2
        out = out (i > 1 ? " " : "") tok[i]
      }
      printf "%s", out
    }' "$1" 2>/dev/null
}
tools_subset() { # new existing
  local _tok
  for _tok in $1; do
    case " $2 " in *" $_tok "*) ;; *) return 1 ;; esac
  done
  return 0
}
tools_difference() { # new old
  local _tok _out=""
  for _tok in $1; do
    case " $2 " in *" $_tok "*) ;; *) _out="${_out:+$_out }$_tok" ;; esac
  done
  printf '%s' "$_out"
}
describe_tools() {
  local _desc="" _part _tok
  for _tok in $1; do
    case "$_tok" in
      edit) _part="editing files" ;; find) _part="finding files" ;;
      read) _part="reading files" ;; write) _part="writing files" ;;
      bash) _part="running shell commands" ;; grep) _part="searching file contents" ;;
      mcp__tortoise__tortoise_write_tool) _part="writing to the graph" ;;
      mcp__tortoise__tortoise_admin_tool) _part="administering the graph" ;;
      mcp__tortoise__tortoise_search) _part="searching the graph" ;;
      mcp__tortoise__tortoise_get) _part="reading a graph entity" ;;
      mcp__tortoise__tortoise_explore) _part="exploring graph connections" ;;
      mcp__tortoise__tortoise_read_tool) _part="reading the graph" ;;
      mcp__tortoise__tortoise_discover_tools) _part="discovering graph tools" ;;
      mcp__tortoise__tortoise_ingest) _part="ingesting knowledge" ;;
      *) _part="the tool '$_tok'" ;;
    esac
    if [ -n "$_desc" ]; then _desc="$_desc, $_part"; else _desc="$_part"; fi
  done
  printf '%s' "$_desc"
}
# ── Foreign-content preservation (#4327) ──────────────────────────────────
merge_skill_file() {
  awk -v rpt="$3" '
    function keyof(s) {
      if (s ~ /^[A-Za-z0-9_.-]+:/) return substr(s, 1, index(s, ":") - 1)
      return ""
    }
    FNR == 1 { f++ }
    { sub(/\r$/, "", $0) }
    { if (f == 1) p[++pn] = $0; else e[++en] = $0 }
    END {
      printf "" > rpt
      if (pn >= 1 && p[1] ~ /^---[ \t]*$/)
        for (i = 2; i <= pn; i++) if (p[i] ~ /^---[ \t]*$/) { p_end = i; break }
      if (en >= 1 && e[1] ~ /^---[ \t]*$/)
        for (i = 2; i <= en; i++) if (e[i] ~ /^---[ \t]*$/) { e_end = i; break }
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
      pbs = p_end + 1
      for (i = pbs; i <= pn; i++) pbody[p[i]] = 1
      ebs = e_end + 1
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
      j = ebs
      while (j <= en && e[j] ~ /^[ \t]*$/) j++
      runn = 0
      while (j <= en && (e[j] ~ /^[ \t]*>/ || e[j] ~ /^[ \t]*$/)) {
        runn++; run[runn] = e[j]; j++
      }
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
        while (pbs <= pn && p[pbs] ~ /^[ \t]*$/) pbs++
      }
      for (i = pbs; i <= pn; i++) print p[i]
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
  ' "$1" "$2" 2>/dev/null
}
# ── Recoverable delivery (#16312) ──────────────────────────────────────────
PENDING_MARKER="$DEST/.tortoise-skills.pending"
RECOVERY_ROOT="$HOME/.tortoise/skill-recovery"
HOST_NAME="$(hostname 2>/dev/null || uname -n 2>/dev/null || echo unknown)"
PENDING_ACTIVE=0
LOCK_ACQUIRED=0
LOCK_TOKEN=""
LOCK_REV=""
CLAIM_FILE=""
RES_TMP=""
LOCK_OWNER_HOST=""
LOCK_OWNER_PID=""
LOCK_MISSING_PENDING_ID=""
REC_DIR=""
STAGE_DIR=""
SNAP=""
PEND_DIR=""
stamp_ok=0
VERIFY_ERR=""
new_token() {
  local _t
  _t="$(od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n' || true)"
  case "$_t" in
    ''|*[!0-9a-f]*) _t="t$(date +%s)$$" ;;
  esac
  printf '%s' "$_t"
}
kv_set() { # file key value (meta only; private dir)
  local _f _k _v _t
  _f="$1"; _k="$2"; _v="$3"
  _t="$(mktemp "${_f}.tmp.XXXXXX" 2>/dev/null || true)"
  [ -n "$_t" ] || return 1
  # Build the replacement into a temp file and rename it into place only when
  # every step succeeds. A failing `awk` used to be swallowed by the trailing
  # `printf`, truncating `meta` to the single new key and dropping the rest.
  if [ -f "$_f" ]; then
    if ! awk -F= -v k="$_k" '$1 != k' "$_f" > "$_t" 2>/dev/null; then
      rm -f "$_t"; return 1
    fi
  else
    : > "$_t" 2>/dev/null || { rm -f "$_t"; return 1; }
  fi
  printf '%s=%s\n' "$_k" "$_v" >> "$_t" 2>/dev/null || { rm -f "$_t"; return 1; }
  mv -f "$_t" "$_f" 2>/dev/null || { rm -f "$_t"; return 1; }
}
state_add() { printf '%s=%s\n' "$2" "$3" >> "$1/state"; }
meta_set() { kv_set "$PEND_DIR/meta" "$1" "$2"; }
ensure_recovery_dirs() {
  local _ou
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
read_marker_fields() { # file -> _M_ID _M_HOST _M_PID _M_STATE _M_REV (single open)
  local _line
  _M_ID=""; _M_HOST=""; _M_PID=""; _M_STATE=""; _M_REV=""
  [ -f "$1" ] && [ ! -L "$1" ] || return 1
  while IFS= read -r _line || [ -n "$_line" ]; do
    case "$_line" in
      id=*)    [ -z "$_M_ID" ]    && _M_ID="${_line#id=}" ;;
      host=*)  [ -z "$_M_HOST" ]  && _M_HOST="${_line#host=}" ;;
      pid=*)   [ -z "$_M_PID" ]   && _M_PID="${_line#pid=}" ;;
      state=*) [ -z "$_M_STATE" ] && _M_STATE="${_line#state=}" ;;
      rev=*)   [ -z "$_M_REV" ]   && _M_REV="${_line#rev=}" ;;
    esac
  done < "$1" 2>/dev/null || return 1
  return 0
}
write_marker() { # file id state [rev]
  local _rev
  _rev="${4:-$(new_token)}"
  printf 'id=%s\nhost=%s\npid=%s\nstate=%s\nrev=%s\n' "$2" "$HOST_NAME" "$$" "$3" "$_rev" > "$1" || return 1
  chmod 600 "$1" 2>/dev/null || return 1
}
acquire_reservation() {
  local _tmp _oh _op _oi _os _or _nt _ns _ckey _claimed _k _cpath _M_ID _M_HOST _M_PID _M_STATE _M_REV
  LOCK_OWNER_HOST=""; LOCK_OWNER_PID=""; LOCK_MISSING_PENDING_ID=""
  LOCK_TOKEN="$(new_token)"
  LOCK_REV="$(new_token)"
  if [ ! -e "$PENDING_MARKER" ] && [ ! -L "$PENDING_MARKER" ]; then
    _tmp="$(mktemp "$DEST/.tortoise-skills.res.XXXXXX" 2>/dev/null || true)"
    [ -n "$_tmp" ] || return 1
    RES_TMP="$_tmp"
    write_marker "$_tmp" "$LOCK_TOKEN" active "$LOCK_REV" || { rm -f "$_tmp"; RES_TMP=""; return 1; }
    if ln "$_tmp" "$PENDING_MARKER" 2>/dev/null; then rm -f "$_tmp"; RES_TMP=""; LOCK_ACQUIRED=1; return 0; fi
    rm -f "$_tmp"; RES_TMP=""
  fi
  read_marker_fields "$PENDING_MARKER" || return 2
  _oi="$_M_ID"; _oh="$_M_HOST"; _op="$_M_PID"; _os="$_M_STATE"; _or="$_M_REV"
  case "$_oi" in ''|*[!0-9A-Za-z_-]*) LOCK_OWNER_HOST="$_oh"; LOCK_OWNER_PID="$_op"; return 2 ;; esac
  case "$_or" in *[!0-9A-Za-z_-]*) LOCK_OWNER_HOST="$_oh"; LOCK_OWNER_PID="$_op"; return 2 ;; esac
  if [ "$_oh" = "$HOST_NAME" ] && is_uint "$_op" && [ "$_op" != "$$" ] \
     && ! kill -0 "$_op" 2>/dev/null; then
    if [ "${_os:-active}" = "pending" ] && [ ! -d "$REC_DIR/pending-$_oi" ]; then LOCK_MISSING_PENDING_ID="$_oi"; return 3; fi
    if [ "${_os:-active}" = "pending" ]; then _nt="$_oi"; _ns="pending"; else _nt="$LOCK_TOKEN"; _ns="active"; fi
    _tmp="$(mktemp "$DEST/.tortoise-skills.res.XXXXXX" 2>/dev/null || true)"
    [ -n "$_tmp" ] || return 1
    RES_TMP="$_tmp"
    write_marker "$_tmp" "$_nt" "$_ns" "$LOCK_REV" || { rm -f "$_tmp"; RES_TMP=""; return 1; }
    # #16312 zero-hole takeover: serialize claimants per marker generation via
    # rev-keyed `ln` claim-chain slots, then re-verify `$PENDING_MARKER` in one
    # open before replacing it atomically with `mv -f` (never unlinking it).
    _ckey="${_or:-${_oi}-${_op}}"
    _claimed=""
    for _k in 0 1 2 3 4; do
      _cpath="$DEST/.tortoise-skills.claim-${_ckey}.${_k}"
      if ln "$_tmp" "$_cpath" 2>/dev/null; then
        _claimed="$_cpath"; CLAIM_FILE="$_cpath"; break
      fi
      if read_marker_fields "$_cpath" && [ "$_M_HOST" = "$HOST_NAME" ] \
         && is_uint "$_M_PID" && [ "$_M_PID" != "$$" ] && ! kill -0 "$_M_PID" 2>/dev/null; then
        continue
      fi
      LOCK_OWNER_HOST="${_M_HOST:-$_oh}"; LOCK_OWNER_PID="${_M_PID:-$_op}"
      rm -f "$_tmp"; RES_TMP=""
      return 2
    done
    [ -n "$_claimed" ] || { LOCK_OWNER_HOST="$_oh"; LOCK_OWNER_PID="$_op"; rm -f "$_tmp"; RES_TMP=""; return 2; }
    if read_marker_fields "$PENDING_MARKER" \
       && [ "$_M_ID" = "$_oi" ] && [ "$_M_HOST" = "$_oh" ] && [ "$_M_PID" = "$_op" ] \
       && [ "$_M_STATE" = "$_os" ] && [ "$_M_REV" = "$_or" ]; then
      if mv -f "$_tmp" "$PENDING_MARKER" 2>/dev/null; then
        RES_TMP=""
        rm -f "$DEST/.tortoise-skills.claim-${_ckey}."* 2>/dev/null || true
        CLAIM_FILE=""
        LOCK_TOKEN="$_nt"
        # #16312: taking over a dead process's `state=pending` marker is a recovery
        # in progress — set PENDING_ACTIVE BEFORE LOCK_ACQUIRED so a signal in the
        # window cannot see PENDING_ACTIVE=0 and delete the marker + $PEND_DIR.
        if [ "$_ns" = "pending" ]; then PENDING_ACTIVE=1; fi
        LOCK_ACQUIRED=1
        return 0
      fi
      LOCK_OWNER_HOST="$_oh"; LOCK_OWNER_PID="$_op"
      rm -f "$_claimed" "$_tmp"; CLAIM_FILE=""; RES_TMP=""
      return 2
    fi
    LOCK_OWNER_HOST="${_M_HOST:-$_oh}"; LOCK_OWNER_PID="${_M_PID:-$_op}"
    rm -f "$_claimed" "$_tmp"; CLAIM_FILE=""; RES_TMP=""
    return 2
  fi
  LOCK_OWNER_HOST="$_oh"; LOCK_OWNER_PID="$_op"
  return 2
}
set_marker_state() { # state
  local _t2 _nrev _M_ID _M_HOST _M_PID _M_STATE _M_REV
  read_marker_fields "$PENDING_MARKER" || return 1
  [ "$_M_ID" = "$LOCK_TOKEN" ] && [ "$_M_PID" = "$$" ] && [ "$_M_HOST" = "$HOST_NAME" ] || return 1
  _nrev="$(new_token)"
  _t2="$(mktemp "$DEST/.tortoise-skills.res.XXXXXX" 2>/dev/null || true)"
  [ -n "$_t2" ] || return 1
  RES_TMP="$_t2"
  write_marker "$_t2" "$LOCK_TOKEN" "$1" "$_nrev" || { rm -f "$_t2"; RES_TMP=""; return 1; }
  if mv -f "$_t2" "$PENDING_MARKER" 2>/dev/null; then RES_TMP=""; LOCK_REV="$_nrev"; return 0; fi
  rm -f "$_t2"; RES_TMP=""; return 1
}
release_reservation() {
  local _M_ID _M_HOST _M_PID _M_STATE _M_REV
  if [ "$LOCK_ACQUIRED" = "1" ]; then
    if read_marker_fields "$PENDING_MARKER" && [ "$_M_ID" = "$LOCK_TOKEN" ] \
       && [ "$_M_PID" = "$$" ] && [ "$_M_HOST" = "$HOST_NAME" ]; then
      rm -f "$PENDING_MARKER"
    fi
  fi
  LOCK_ACQUIRED=0
}
clean_dead_claims() {
  local _cf _M_ID _M_HOST _M_PID _M_STATE _M_REV
  for _cf in "$DEST"/.tortoise-skills.claim-*; do
    [ -f "$_cf" ] && [ ! -L "$_cf" ] || continue
    read_marker_fields "$_cf" || continue
    if [ "$_M_HOST" = "$HOST_NAME" ] && is_uint "$_M_PID" && [ "$_M_PID" != "$$" ] \
       && ! kill -0 "$_M_PID" 2>/dev/null; then
      rm -f "$_cf" 2>/dev/null || true
    fi
  done
}
clean_stage_dir() {
  if [ -n "$STAGE_DIR" ]; then
    case "$STAGE_DIR" in
      "$DEST"/.tortoise-skills.stage-*) rm -rf "$STAGE_DIR" 2>/dev/null || true ;;
    esac
  fi
  STAGE_DIR=""
  SNAP=""
}
clean_owned_temps() {
  local _cs
  for _cs in "${SKILLS[@]}"; do
    rm -f "$DEST/$_cs/.SKILL.md.new."* "$DEST/$_cs/.SKILL.md.restore."* "$DEST/$_cs/.SKILL.md.bak."* 2>/dev/null || true
  done
  rm -f "$DEST"/.tortoise-stamp.* 2>/dev/null || true
}
# #16312: a rollback must also drop the installer's OWN `SKILL.md.bak` and any
# now-empty skill directory (a fresh install/migration with no prior dir), even
# for skills the restore loop skips (`prior`-classified, pre-`mv` interruption)
# or the `_any=0` early exit. `clean_owned_temps` runs first so a leftover
# `.SKILL.md.new.*`/`.bak.*` temp cannot keep `rmdir` from succeeding.
clean_rollback_leftovers() {
  local _cs _dp _bsrc
  clean_owned_temps
  for _cs in "${SKILLS[@]}"; do
    if [ "$(field_of "$PEND_DIR/meta" "backup-$_cs")" = "1" ] && [ -f "$DEST/$_cs/SKILL.md.bak" ] && [ ! -L "$DEST/$_cs/SKILL.md.bak" ]; then
      _bsrc="$PEND_DIR/prior-$_cs.copy1"
      if [ "$(field_of "$PEND_DIR/state" "prior-$_cs.present")" != "1" ]; then _bsrc="$PEND_DIR/source-$_cs.copy1"; fi
      if cmp -s "$DEST/$_cs/SKILL.md.bak" "$_bsrc" 2>/dev/null; then rm -f "$DEST/$_cs/SKILL.md.bak" 2>/dev/null || true; fi
    fi
    _dp="$(field_of "$PEND_DIR/state" "prior-$_cs.dirpresent")"
    if [ "$_dp" = "0" ] && [ -d "$DEST/$_cs" ] && [ ! -L "$DEST/$_cs" ]; then
      rmdir "$DEST/$_cs" 2>/dev/null || true
    fi
  done
}
remove_pending_dir() {
  if [ -n "$PEND_DIR" ]; then
    case "$PEND_DIR" in
      "$REC_DIR"/pending-*) rm -rf "$PEND_DIR" 2>/dev/null || true ;;
    esac
  fi
  PEND_DIR=""
}
cleanup_on_abort() {
  local _rc
  _rc="$1"
  set +e
  if [ -n "${CLAIM_FILE:-}" ]; then rm -f "$CLAIM_FILE" 2>/dev/null || true; CLAIM_FILE=""; fi
  if [ -n "${RES_TMP:-}" ]; then rm -f "$RES_TMP" 2>/dev/null || true; RES_TMP=""; fi
  if [ "$PENDING_ACTIVE" = "0" ]; then remove_pending_dir; clean_stage_dir; release_reservation; fi
  if [ "$LOCK_ACQUIRED" = "1" ]; then rm -f "$DEST"/.tortoise-stamp.* 2>/dev/null || true; fi
  exit "$_rc"
}
# Last-resort cleanup for an unexpected `set -e` abort (e.g. a closed fd 2) that
# bypassed delivery_fail / the signal traps. Idempotent; disarmed on clean
# return, so it only fires on a path that otherwise leaks reservation/stage
# state. When PENDING_ACTIVE=1 (recovery in progress) it deliberately preserves
# the marker + $PEND_DIR so the next run can finish the recovery.
cleanup_on_exit() {
  local _rc=$?
  set +e
  if [ -n "${CLAIM_FILE:-}" ]; then rm -f "$CLAIM_FILE" 2>/dev/null || true; CLAIM_FILE=""; fi
  if [ -n "${RES_TMP:-}" ]; then rm -f "$RES_TMP" 2>/dev/null || true; RES_TMP=""; fi
  if [ "$PENDING_ACTIVE" = "0" ]; then remove_pending_dir; clean_stage_dir; release_reservation; fi
  if [ "$LOCK_ACQUIRED" = "1" ]; then rm -f "$DEST"/.tortoise-stamp.* 2>/dev/null || true; fi
  return "$_rc"
}
# ── Private state copies and verification ─────────────────────────────────
save_copy_pair() { # dir key src [stored_mode]
  local _d _k _src _m _mo
  _d="$1"; _k="$2"; _src="$3"; _mo="${4:-}"
  _m="$(mode_of "$_src")"; valid_mode "$_m" || return 1
  [ -n "$_mo" ] || _mo="$_m"
  cp "$_src" "$_d/$_k.copy1" || return 1
  chmod 600 "$_d/$_k.copy1" 2>/dev/null || return 1
  cmp -s "$_src" "$_d/$_k.copy1" || return 1
  if [ -z "$SHA_TOOL" ]; then cp "$_src" "$_d/$_k.copy2" || return 1; chmod 600 "$_d/$_k.copy2" 2>/dev/null || return 1; cmp -s "$_d/$_k.copy1" "$_d/$_k.copy2" || return 1; [ "$(inode_of "$_d/$_k.copy1")" != "$(inode_of "$_d/$_k.copy2")" ] || return 1; fi
  state_add "$_d" "$_k.present" 1
  state_add "$_d" "$_k.mode" "$_mo"
  return 0
}
save_absent() { # dir key
  state_add "$1" "$2.present" 0
  state_add "$1" "$2.mode" ""
  return 0
}
carry_key() { # src_dir dst_dir key
  local _sd _dd _k _pv _pm
  _sd="$1"; _dd="$2"; _k="$3"
  _pv="$(field_of "$_sd/state" "$_k.present")"
  _pm="$(field_of "$_sd/state" "$_k.mode")"
  state_add "$_dd" "$_k.present" "$_pv"
  state_add "$_dd" "$_k.mode" "$_pm"
  if [ "$_pv" = "1" ]; then
    cp "$_sd/$_k.copy1" "$_dd/$_k.copy1" || return 1
    chmod 600 "$_dd/$_k.copy1" 2>/dev/null || return 1
    cmp -s "$_sd/$_k.copy1" "$_dd/$_k.copy1" || return 1
    if [ -z "$SHA_TOOL" ]; then cp "$_sd/$_k.copy2" "$_dd/$_k.copy2" || return 1; chmod 600 "$_dd/$_k.copy2" 2>/dev/null || return 1; cmp -s "$_dd/$_k.copy1" "$_dd/$_k.copy2" || return 1; [ "$(inode_of "$_dd/$_k.copy1")" != "$(inode_of "$_dd/$_k.copy2")" ] || return 1; fi
  fi
  return 0
}
state_matches() { # file dir key
  local _file _dir _key _pv _pm _st
  _file="$1"; _dir="$2"; _key="$3"
  _pv="$(field_of "$_dir/state" "$_key.present")"
  case "$_pv" in
    0)
      [ ! -e "$_file" ] && [ ! -L "$_file" ] && return 0
      return 1 ;;
    1)
      [ -f "$_file" ] && [ ! -L "$_file" ] || return 1
      _pm="$(field_of "$_dir/state" "$_key.mode")"
      valid_mode "$_pm" || return 1
      _st="$(stat -c '%a %h' "$_file" 2>/dev/null || stat -f '%Lp %l' "$_file" 2>/dev/null || true)"
      [ "${_st%% *}" = "$_pm" ] && [ "${_st##* }" = "1" ] || return 1
      cmp -s "$_file" "$_dir/$_key.copy1" || return 1
      return 0 ;;
  esac
  return 1
}
receipt_state_matches() { # file dir key — like state_matches, but a DIRECTORY at
                          # the receipt path matches the "no receipt" (present=0)
                          # state instead of reading as a conflict. Skill files
                          # keep state_matches' strict absent check.
  if [ -d "$1" ] && [ ! -L "$1" ] && [ "$(field_of "$2/state" "$3.present")" = "0" ]; then
    return 0
  fi
  state_matches "$1" "$2" "$3"
}
generate_integrity() { # dir
  local _d _t _h _f _b
  _d="$1"
  [ -n "$SHA_TOOL" ] || return 0
  _t="$_d/integrity.tmp.$$"
  : > "$_t" || return 1
  _h="$(sha256_of "$_d/state" 2>/dev/null || true)"
  [ -n "$_h" ] || { rm -f "$_t"; return 1; }
  printf 'state=%s\n' "$_h" >> "$_t" || { rm -f "$_t"; return 1; }
  for _f in "$_d"/*; do
    [ -f "$_f" ] || continue
    _b="${_f##*/}"
    case "$_b" in state|integrity|integrity.tmp.*|meta|meta.tmp.*|*.tmp.*) continue ;; esac
    _h="$(sha256_of "$_f" 2>/dev/null || true)"
    [ -n "$_h" ] || { rm -f "$_t"; return 1; }
    printf '%s=%s\n' "$_b" "$_h" >> "$_t" || { rm -f "$_t"; return 1; }
  done
  chmod 600 "$_t" 2>/dev/null || true
  mv -f "$_t" "$_d/integrity"
}
vfail() { VERIFY_ERR="$1"; return 1; }
_check_state_key() { # dir key
  local _d _k _pv _pm _c1 _c2
  _d="$1"; _k="$2"
  _pv="$(field_of "$_d/state" "$_k.present")"
  case "$_pv" in 0|1) ;; *) vfail "invalid saved state entry: $_k in $_d/state"; return 1 ;; esac
  _pm="$(field_of "$_d/state" "$_k.mode")"
  if [ "$_pv" = "1" ]; then
    valid_mode "$_pm" || { vfail "invalid saved mode for $_k in $_d/state"; return 1; }
    _c1="$_d/$_k.copy1"
    [ -f "$_c1" ] && [ ! -L "$_c1" ] || { vfail "saved copy missing: $_c1"; return 1; }
    if [ -n "$SHA_TOOL" ]; then
      grep -q "^${_k}\.copy1=" "$_d/integrity" 2>/dev/null || { vfail "saved copy not covered by integrity: $_c1"; return 1; }
    else
      _c2="$_d/$_k.copy2"
      [ -f "$_c2" ] && [ ! -L "$_c2" ] || { vfail "second saved copy missing: $_c2"; return 1; }
      cmp -s "$_c1" "$_c2" || { vfail "saved copies disagree: $_c1"; return 1; }
      [ "$(inode_of "$_c1")" != "$(inode_of "$_c2")" ] || { vfail "saved copies share an inode: $_c1"; return 1; }
    fi
  fi
  return 0
}
verify_state_dir() { # dir
  local _d _seen_state _ln _n _h _f _g _s _dv
  _d="$1"; VERIFY_ERR=""
  [ -d "$_d" ] && [ ! -L "$_d" ] || { vfail "recovery directory missing or linked: $_d"; return 1; }
  private_dir_ok "$_d" || { vfail "recovery directory is not private: $_d"; return 1; }
  [ -f "$_d/state" ] && [ ! -L "$_d/state" ] || { vfail "saved state metadata missing: $_d/state"; return 1; }
  [ -f "$_d/meta" ] && [ ! -L "$_d/meta" ] || { vfail "pending metadata missing: $_d/meta"; return 1; }
  if [ -n "$SHA_TOOL" ]; then
    [ -f "$_d/integrity" ] && [ ! -L "$_d/integrity" ] || { vfail "integrity record missing: $_d/integrity"; return 1; }
    _seen_state=0
    while IFS= read -r _ln || [ -n "$_ln" ]; do
      case "$_ln" in *=*) _n="${_ln%%=*}"; _h="${_ln#*=}" ;; *) vfail "malformed integrity line in $_d/integrity"; return 1 ;; esac
      if [ "$_n" = "state" ]; then _f="$_d/state"; _seen_state=1; else
        case "$_n" in ''|*/*|.*|*..*) vfail "unsafe integrity entry $_n"; return 1 ;; esac
        _f="$_d/$_n"
      fi
      [ -f "$_f" ] && [ ! -L "$_f" ] || { vfail "saved recovery file missing: $_f"; return 1; }
      _g="$(sha256_of "$_f" 2>/dev/null || true)"
      [ -n "$_g" ] && [ "$_g" = "$_h" ] || { vfail "saved recovery file failed its digest: $_f"; return 1; }
    done < "$_d/integrity"
    [ "$_seen_state" = "1" ] || { vfail "saved state metadata not covered by integrity: $_d/state"; return 1; }
  else
    [ -f "$_d/state.copy2" ] && [ ! -L "$_d/state.copy2" ] || { vfail "second saved metadata copy missing: $_d/state.copy2"; return 1; }
    cmp -s "$_d/state" "$_d/state.copy2" || { vfail "saved metadata copies disagree: $_d/state"; return 1; }
    [ "$(inode_of "$_d/state")" != "$(inode_of "$_d/state.copy2")" ] || { vfail "saved metadata copies share an inode: $_d/state"; return 1; }
  fi
  for _s in "${SKILLS[@]}"; do
    _check_state_key "$_d" "prior-$_s" || return 1
    _check_state_key "$_d" "proposed-$_s" || return 1
    _dv="$(field_of "$_d/state" "prior-$_s.dirpresent")"
    case "$_dv" in 0|1) ;; *) vfail "invalid saved directory state for $_s in $_d/state"; return 1 ;; esac
    # The legacy source copy is the recovery's proof of the pre-migration file;
    # verify it too — without SHA the paired copy is its only integrity check.
    if [ "$(field_of "$_d/meta" "source-$_s")" = "legacy" ]; then
      _check_state_key "$_d" "source-$_s" || return 1
    fi
  done
  _check_state_key "$_d" "receipt-prior" || return 1
  _check_state_key "$_d" "receipt-proposed" || return 1
  return 0
}
classify_skill() { # file skill
  if state_matches "$1" "$PEND_DIR" "prior-$2"; then printf 'prior'
  elif state_matches "$1" "$PEND_DIR" "proposed-$2"; then printf 'proposed'
  else printf 'conflict'; fi
}
classify_receipt() {
  if receipt_state_matches "$STAMP" "$PEND_DIR" "receipt-prior"; then printf 'prior'; return 0; fi
  if receipt_state_matches "$STAMP" "$PEND_DIR" "receipt-proposed"; then printf 'proposed'; return 0; fi
  if [ "$(field_of "$PEND_DIR/state" "receipt-prior.present")" = "1" ] \
     && [ ! -e "$STAMP" ] && [ ! -L "$STAMP" ]; then
    printf 'parked'; return 0
  fi
  printf 'conflict'
}
save_edited_copy() { # skill
  local _es _src _pm _h _edir _ou _dst
  _es="$1"
  _src="$PEND_DIR/prior-$_es.copy1"
  [ -f "$_src" ] || return 1
  _pm="$(field_of "$PEND_DIR/state" "prior-$_es.mode")"
  _h="$(file_digest "$_src")" || return 1
  _edir="$REC_DIR/edits"
  if [ ! -d "$_edir" ]; then
    _ou="$(umask)"; umask 077
    mkdir -p "$_edir" || { umask "$_ou"; return 1; }
    umask "$_ou"
    chmod 700 "$_edir" 2>/dev/null || return 1
  fi
  private_dir_ok "$_edir" || return 1
  _dst="$_edir/$_es-$_h"
  if [ ! -f "$_dst" ]; then
    cp "$_src" "$_dst" || return 1
    if valid_mode "$_pm"; then chmod "$_pm" "$_dst" 2>/dev/null || chmod 600 "$_dst"; else chmod 600 "$_dst"; fi
    cmp -s "$_src" "$_dst" || return 1
  fi
  printf '%s\n' "$_dst"
}
recover_conflict() { # message [live-file] [recoverable-original]
  local _cf_msg="${1:-}" _cf_live="${2:-}" _cf_orig="${3:-}"
  meta_set phase unresolved 2>/dev/null || true
  if [ -n "$_cf_msg" ]; then emit_err "  ✗ $_cf_msg"; fi
  if [ -n "$_cf_live" ]; then emit_err "      conflicting live file: $_cf_live"; fi
  if [ -n "$_cf_orig" ]; then emit_err "      recoverable original: $_cf_orig"; fi
  return 3
}
recover_pending() { # token
  local _tok _phase _sd _conflict _any _st _rst _dest _pv _pm _sib _rpv _rpm _rtmp _orig _bsrc _consent_key s
  _tok="$1"
  case "$_tok" in ''|*[!0-9A-Za-z_-]*) emit_err "  ✗ invalid pending identifier"; return 3 ;; esac
  PEND_DIR="$REC_DIR/pending-$_tok"
  # #16312: an INT/TERM/HUP landing mid-rollback must NOT run the
  # PENDING_ACTIVE=0 cleanup — deleting $PEND_DIR and the marker would strand a
  # half-restored set. Treat recovery as an active update until it finishes.
  PENDING_ACTIVE=1
  if ! verify_state_dir "$PEND_DIR"; then emit_err "  ✗ pending update record is missing or damaged — no downloads and no live changes"; emit_err "      detail: $VERIFY_ERR"; emit_err "      recovery location: $PEND_DIR"; return 3; fi
  _phase="$(field_of "$PEND_DIR/meta" phase)"
  _sd="$DEST/.tortoise-skills.stage-$_tok"
  if [ "$_phase" = "completed" ] || [ "$_phase" = "completed_advisory" ]; then
    case "$_sd" in "$DEST"/.tortoise-skills.stage-*) rm -rf "$_sd" 2>/dev/null || true ;; esac
    # #16312: drop the cached consent bound to this now-applied update BEFORE the
    # record goes, so reverting narrowed permissions via `.bak` cannot reuse it.
    _consent_key="$(field_of "$PEND_DIR/meta" "consent_key")"
    if [ -n "$_consent_key" ]; then rm -f "$REC_DIR/consent-$_consent_key" 2>/dev/null || true; fi
    # Release the pending marker BEFORE dropping the record: a crash between the
    # two must not strand `state=pending` with no $PEND_DIR to recover from.
    if ! set_marker_state active >/dev/null 2>&1; then
      emit_err "  ✗ could not release the pending reservation; recovery record kept at: $PEND_DIR"
      return 3
    fi
    clean_owned_temps; remove_pending_dir
    PENDING_ACTIVE=0
    emit_err "  ✓ the previous skills update had completed; pending record closed"
    return 0
  fi
  _conflict=0; _any=0
  for s in "${SKILLS[@]}"; do
    _st="$(classify_skill "$DEST/$s/SKILL.md" "$s")"
    case "$_st" in proposed) _any=1 ;; conflict) _conflict=1 ;; esac
  done
  _rst="$(classify_receipt)"
  case "$_rst" in proposed|parked) _any=1 ;; conflict) _conflict=1 ;; esac
  if [ "$_conflict" = "1" ]; then
    meta_set phase unresolved 2>/dev/null || true
    emit_err "  ✗ unresolved interrupted update — a live file or receipt matches neither saved state"
    for s in "${SKILLS[@]}"; do
      if [ "$(classify_skill "$DEST/$s/SKILL.md" "$s")" = "conflict" ]; then
        emit_err "      conflicting live file: $DEST/$s/SKILL.md"
        _orig="(none — this skill did not exist before the update)"
        if [ "$(field_of "$PEND_DIR/state" "prior-$s.present")" = "1" ]; then _orig="$PEND_DIR/prior-$s.copy1"; fi
        emit_err "      recoverable original: $_orig"
      fi
    done
    if [ "$_rst" = "conflict" ]; then
      _orig="(none — no receipt existed before the update)"
      if [ "$(field_of "$PEND_DIR/state" "receipt-prior.present")" = "1" ]; then _orig="$PEND_DIR/receipt-prior.copy1"; fi
      emit_err "      conflicting live receipt: $STAMP"
      emit_err "      recoverable original: $_orig"
    fi
    emit_err "      recovery record kept at: $PEND_DIR"
    emit_err "      inspect and copy from that private folder before retrying; nothing was downloaded"
    return 3
  fi
  if [ "$_any" = "0" ]; then
    case "$_sd" in "$DEST"/.tortoise-skills.stage-*) rm -rf "$_sd" 2>/dev/null || true ;; esac
    if ! set_marker_state active >/dev/null 2>&1; then
      emit_err "  ✗ could not release the pending reservation; recovery record kept at: $PEND_DIR"
      return 3
    fi
    clean_rollback_leftovers; remove_pending_dir
    PENDING_ACTIVE=0
    emit_err "  ✓ interrupted run stopped before changing any installed file; previous set intact"
    return 0
  fi
  if [ "$_rst" = "proposed" ] && [ -f "$STAMP" ] && [ ! -L "$STAMP" ]; then
    if ! mv "$STAMP" "$PEND_DIR/setaside-receipt" 2>/dev/null; then recover_conflict "could not set aside the uncommitted receipt; recovery record kept at: $PEND_DIR" || return 3; fi
  fi
  for s in "${SKILLS[@]}"; do
    [ "$(classify_skill "$DEST/$s/SKILL.md" "$s")" = "proposed" ] || continue
    _dest="$DEST/$s/SKILL.md"
    _pv="$(field_of "$PEND_DIR/state" "prior-$s.present")"
    _pm="$(field_of "$PEND_DIR/state" "prior-$s.mode")"
    _orig="$PEND_DIR/prior-$s.copy1"
    if [ "$_pv" = "1" ]; then
      if [ ! -d "$DEST/$s" ]; then mkdir -p "$DEST/$s" 2>/dev/null || recover_conflict "could not prepare $DEST/$s for restore" || return 3; fi
      _sib="$(mktemp "$DEST/$s/.SKILL.md.restore.XXXXXX" 2>/dev/null || true)"
      if [ -z "$_sib" ] || ! cp "$_orig" "$_sib" || ! chmod "$_pm" "$_sib" 2>/dev/null || ! cmp -s "$_sib" "$_orig"; then [ -n "$_sib" ] && rm -f "$_sib"; recover_conflict "could not verify the restored copy for $s" "$_dest" "$_orig" || return 3; fi
      if [ "$(classify_skill "$_dest" "$s")" != "proposed" ]; then rm -f "$_sib"; recover_conflict "$s changed while recovering" "$_dest" "$_orig" || return 3; fi
      check_path_links_rc "$DEST" || { rm -f "$_sib"; recover_conflict "a linked path component appeared while recovering $s" "$_dest" "$_orig" || return 3; }
      [ ! -L "$DEST/$s" ] || { rm -f "$_sib"; recover_conflict "a linked skill directory appeared while recovering $s" "$_dest" "$_orig" || return 3; }
      [ ! -L "$_dest" ] || { rm -f "$_sib"; recover_conflict "a linked destination file appeared while recovering $s" "$_dest" "$_orig" || return 3; }
      if ! mv -f "$_sib" "$_dest" 2>/dev/null; then rm -f "$_sib"; recover_conflict "could not restore $s" "$_dest" "$_orig" || return 3; fi
    else
      if [ "$(classify_skill "$_dest" "$s")" != "proposed" ]; then recover_conflict "$s changed while recovering" "$_dest" || return 3; fi
      if ! rm -f "$_dest" 2>/dev/null; then recover_conflict "could not remove newly installed $s" "$_dest" || return 3; fi
      if [ "$(field_of "$PEND_DIR/state" "prior-$s.dirpresent")" = "0" ]; then
        # #16312: a fresh legacy migration creates $DEST/$s/SKILL.md.bak, and a
        # pre-`mv` interruption can leave `.SKILL.md.new.*`/`.bak.*` temps, so
        # clean the temps BEFORE rmdir (a non-empty dir is never removed) and
        # drop the backup we created.
        clean_owned_temps
        if [ "$(field_of "$PEND_DIR/meta" "backup-$s")" = "1" ]; then
          rm -f "$DEST/$s/SKILL.md.bak" 2>/dev/null || true
        fi
        rmdir "$DEST/$s" 2>/dev/null || true
      fi
    fi
  done
  _rpv="$(field_of "$PEND_DIR/state" "receipt-prior.present")"
  if [ "$_rst" != "prior" ]; then
    if [ "$_rpv" = "1" ]; then
      _rpm="$(field_of "$PEND_DIR/state" "receipt-prior.mode")"
      _rtmp="$(mktemp "$DEST/.tortoise-stamp.restore.XXXXXX" 2>/dev/null || true)"
      if [ -z "$_rtmp" ] || ! cp "$PEND_DIR/receipt-prior.copy1" "$_rtmp" || ! chmod "$_rpm" "$_rtmp" 2>/dev/null \
         || ! cmp -s "$_rtmp" "$PEND_DIR/receipt-prior.copy1" || ! mv -f "$_rtmp" "$STAMP" 2>/dev/null; then
        [ -n "$_rtmp" ] && rm -f "$_rtmp"
        recover_conflict "could not restore the prior receipt" "$STAMP" "$PEND_DIR/receipt-prior.copy1" || return 3
      fi
    elif [ -e "$STAMP" ] || [ -L "$STAMP" ]; then
      recover_conflict "a receipt not written by this attempt appeared; left untouched" "$STAMP" || return 3
    fi
  fi
  for s in "${SKILLS[@]}"; do
    if ! state_matches "$DEST/$s/SKILL.md" "$PEND_DIR" "prior-$s"; then
      _orig=""
      if [ "$(field_of "$PEND_DIR/state" "prior-$s.present")" = "1" ]; then _orig="$PEND_DIR/prior-$s.copy1"; fi
      recover_conflict "prior state of $s could not be verified" "$DEST/$s/SKILL.md" "$_orig" || return 3
    fi
  done
  if ! receipt_state_matches "$STAMP" "$PEND_DIR" "receipt-prior"; then recover_conflict "prior receipt could not be verified" "$STAMP" "$PEND_DIR/receipt-prior.copy1" || return 3; fi
  case "$_sd" in "$DEST"/.tortoise-skills.stage-*) rm -rf "$_sd" 2>/dev/null || true ;; esac
  if ! set_marker_state active >/dev/null 2>&1; then
    emit_err "  ✗ could not release the pending reservation; recovery record kept at: $PEND_DIR"
    return 3
  fi
  clean_rollback_leftovers; remove_pending_dir
  PENDING_ACTIVE=0
  emit_err "  ✓ restored the previous complete skills set and receipt after an interrupted update"
  return 0
}
file_digest_or_empty() { file_digest "$1" 2>/dev/null || true; }
build_receipt_file() { # output
  local _s
  {
    echo "# Tortoise skills install manifest — written by install-tortoise-skills.sh."
    echo "# Do not edit by hand; re-run the installer to refresh this stamp."
    echo "skills_version=$SKILLS_VERSION"
    echo "harness=$HARNESS"
    echo "source=$SKILLS_BASE"
    echo "skills=${SKILLS[*]}"
    case "$HARNESS" in
      codex|antigravity) echo "compatible_harnesses=antigravity codex" ;;
    esac
    if [ -n "$SHA_TOOL" ]; then
      for _s in "${SKILLS[@]}"; do
        printf 'sha256.%s=%s\n' "$_s" "$(sha256_of "$STAGE_DIR/$_s.proposed")"
      done
    fi
  } > "$1"
}
recheck_sources() {
  local _s _from
  # #16312 security: a concurrent process can swap $DEST or a skill dir for a
  # symlink after the startup checks ran; mkdir/mktemp/mv later would follow it.
  if [ -L "$DEST" ]; then echo "  ✗ linked destination appeared during update: $DEST" >&2; return 1; fi
  check_path_links_rc "$DEST" || { echo "  ✗ linked path component appeared during update: $DEST" >&2; return 1; }
  for _s in "${SKILLS[@]}"; do
    [ ! -L "$DEST/$_s" ] || { echo "  ✗ linked skill directory appeared during update: $DEST/$_s" >&2; return 1; }
    [ ! -L "$DEST/$_s/SKILL.md" ] || { echo "  ✗ linked destination file appeared during update: $DEST/$_s/SKILL.md" >&2; return 1; }
  done
  for _s in "${SKILLS[@]}"; do
    _from="$(field_of "$SNAP/state" "source-$_s.from")"
    case "$_from" in
      prior)
        if ! state_matches "$DEST/$_s/SKILL.md" "$SNAP" "prior-$_s"; then
          echo "  ✗ changed during update: $DEST/$_s/SKILL.md" >&2; return 1
        fi ;;
      legacy)
        if ! state_matches "$LEGACY_DEST/$_s/SKILL.md" "$SNAP" "source-$_s"; then echo "  ✗ changed during update: $LEGACY_DEST/$_s/SKILL.md" >&2; return 1; fi
        if ! state_matches "$DEST/$_s/SKILL.md" "$SNAP" "prior-$_s"; then
          echo "  ✗ changed during update: $DEST/$_s/SKILL.md" >&2; return 1
        fi ;;
      none)
        if ! state_matches "$DEST/$_s/SKILL.md" "$SNAP" "prior-$_s"; then echo "  ✗ changed during update: $DEST/$_s/SKILL.md" >&2; return 1; fi
        if [ -n "$LEGACY_DEST" ] && { [ -e "$LEGACY_DEST/$_s/SKILL.md" ] || [ -L "$LEGACY_DEST/$_s/SKILL.md" ]; }; then
          echo "  ✗ competing copy appeared during update: $LEGACY_DEST/$_s/SKILL.md" >&2; return 1
        fi ;;
    esac
  done
  if [ "$(field_of "$SNAP/state" "receipt-prior.present")" = "1" ]; then
    if ! state_matches "$STAMP" "$SNAP" "receipt-prior"; then echo "  ✗ changed during update: $STAMP" >&2; return 1; fi
  else
    if [ -f "$STAMP" ] && [ ! -L "$STAMP" ]; then echo "  ✗ changed during update: $STAMP" >&2; return 1; fi
  fi
  return 0
}
delivery_fail() { # message
  emit_err "  ✗ $1"
  if [ "$PENDING_ACTIVE" = "1" ]; then
    if recover_pending "$LOCK_TOKEN"; then emit_err "      the previous complete set was restored; nothing was left half-updated"; else emit_err "      recovery conflict left for inspection at: $PEND_DIR"; trap - INT TERM HUP; exit 1; fi
  else
    remove_pending_dir
  fi
  clean_stage_dir
  release_reservation
  trap - INT TERM HUP
  exit 1
}
curl_fetch() { # url out — pin the transport to HTTPS for the production scheme.
  case "$1" in
    https://*) curl -fsSL --proto '=https' --proto-redir '=https' --max-time 20 "$1" -o "$2" ;;
    *)         curl -fsSL --max-time 20 "$1" -o "$2" ;;
  esac
}
run_skills_delivery() {
  local _rc _arc _mstate _ou _tmp _dest _legacy _ht _hl _dp _from _raw _prop _rep _pm _needs_consent _summary _key_src _approved _nrc _rrc _new _old _orc _act _added _plain _srcfile _recorded _diskh _any_update _receipt_changed _ckey _cfile _accepted _cached _had_tty _timed _ans _write_consent _tty_ok _prior_present _btmp _new_backup _pmode _sib _published _stmp _prior_stamp _keep _kind _ws _text _epath _ns _src _s _wl _rl _nm _bk_src _bk_mode
  trap 'cleanup_on_abort 130' INT
  trap 'cleanup_on_abort 143' TERM
  trap 'cleanup_on_abort 129' HUP
  trap 'cleanup_on_exit' EXIT
  DEST_PHYS="$(CDPATH='' cd -P -- "$DEST" 2>/dev/null && pwd -P)" || { echo "  ✗ could not resolve $DEST" >&2; exit 1; }
  REC_DIR="$RECOVERY_ROOT/$(sha_string "$DEST_PHYS")"
  if acquire_reservation; then
    :
  else
    _arc=$?
    if [ "$_arc" = "2" ]; then
      emit_err "  ✗ another skills update holds the reservation for $DEST — nothing was changed"
      emit_err "      live owner host=${LOCK_OWNER_HOST:-unknown} pid=${LOCK_OWNER_PID:-unknown}"
    elif [ "$_arc" = "3" ]; then
      emit_err "  ✗ a pending update for this destination has no recovery record in this HOME — nothing was changed or downloaded"
      emit_err "      pending id ${LOCK_MISSING_PENDING_ID:-unknown}; run from the HOME that started the update with its verified recovery record"
    else
      emit_err "  ✗ could not reserve the destination $DEST — nothing was changed"
    fi
    trap - INT TERM HUP EXIT
    exit 1
  fi
  _mstate="$(field_of "$PENDING_MARKER" state)"
  if [ "$_mstate" = "pending" ]; then
    if ! recover_pending "$LOCK_TOKEN"; then trap - INT TERM HUP; exit 1; fi
    # #16312: recovery restored the parked receipt, so ownership and the
    # previous version must be re-read before the migration/competing-location
    # checks and the version-transition report below.
    read_ownership
  else
    PENDING_ACTIVE=0
    rm -rf "$DEST"/.tortoise-skills.stage-* 2>/dev/null || true
    rm -f "$DEST"/.tortoise-skills.res.* "$DEST"/.tortoise-skills.stale.* 2>/dev/null || true
    clean_owned_temps
  fi
  clean_dead_claims
  ensure_recovery_dirs || delivery_fail "unsafe, linked or shared recovery storage at $RECOVERY_ROOT — nothing was changed"
  STAGE_DIR="$DEST/.tortoise-skills.stage-$LOCK_TOKEN"
  _ou="$(umask)"; umask 077
  if ! mkdir "$STAGE_DIR" 2>/dev/null; then umask "$_ou"; delivery_fail "could not create a private staging directory beside $DEST"; fi
  umask "$_ou"
  chmod 700 "$STAGE_DIR" 2>/dev/null || true
  SNAP="$STAGE_DIR/snap"
  _ou="$(umask)"; umask 077
  mkdir "$SNAP" 2>/dev/null || { umask "$_ou"; delivery_fail "could not create a private snapshot directory beside $DEST"; }
  umask "$_ou"
  chmod 700 "$SNAP" 2>/dev/null || true
  for s in "${SKILLS[@]}"; do
    _tmp="$(mktemp "$STAGE_DIR/$s.raw.XXXXXX" 2>/dev/null || true)"
    if [ -z "$_tmp" ] || ! curl_fetch "$SKILLS_BASE/$s/SKILL.md" "$_tmp" || [ -L "$_tmp" ]; then [ -n "$_tmp" ] && rm -f "$_tmp"; delivery_fail "$s — download failed ($SKILLS_BASE/$s/SKILL.md); no installed files were changed"; fi
    if ! grep -q "^name: $s$" "$_tmp" 2>/dev/null; then rm -f "$_tmp"; delivery_fail "$s — download failed or payload was not the skill file ($SKILLS_BASE/$s/SKILL.md)"; fi
    if ! validate_payload_file "$_tmp" "$s"; then rm -f "$_tmp"; delivery_fail "$s — payload was incomplete or empty ($SKILLS_BASE/$s/SKILL.md); no installed files were changed"; fi
    if ! mv "$_tmp" "$STAGE_DIR/$s.raw"; then delivery_fail "$s — could not stage downloaded payload"; fi
  done
  for s in "${SKILLS[@]}"; do
    _dest="$DEST/$s/SKILL.md"
    _legacy=""
    if [ -n "$LEGACY_DEST" ]; then _legacy="$LEGACY_DEST/$s/SKILL.md"; fi
    _ht=0; _hl=0
    if [ -e "$_dest" ] || [ -L "$_dest" ]; then _ht=1; fi
    if [ -n "$_legacy" ] && { [ -e "$_legacy" ] || [ -L "$_legacy" ]; }; then _hl=1; fi
    if [ "$_ht" = "1" ] && [ "$_hl" = "1" ] && [ "$TARGET_OWNED" != "1" ]; then delivery_fail "competing skill locations: $_dest and $_legacy"; fi
    if [ "$_ht" = "1" ]; then
      if [ -L "$_dest" ] || [ ! -f "$_dest" ] || [ "$(nlink_of "$_dest")" != "1" ]; then delivery_fail "$s — destination $_dest is linked, not regular, or hardlinked; nothing was changed"; fi
      save_copy_pair "$SNAP" "prior-$s" "$_dest" || delivery_fail "could not verify the saved previous copy of $s"
      if [ -d "$DEST/$s" ]; then _dp=1; else _dp=0; fi
      state_add "$SNAP" "prior-$s.dirpresent" "$_dp" || delivery_fail "could not record directory state for $s"
      state_add "$SNAP" "source-$s.from" prior || delivery_fail "could not record source for $s"
      state_add "$SNAP" "source-$s.present" 1
      state_add "$SNAP" "source-$s.mode" "$(field_of "$SNAP/state" "prior-$s.mode")"
    elif [ "$_hl" = "1" ]; then
      if [ -L "$_legacy" ] || [ ! -f "$_legacy" ] || [ "$(nlink_of "$_legacy")" != "1" ]; then delivery_fail "$s — legacy copy $_legacy is linked or not a regular file"; fi
      grep -q "^name: $s$" "$_legacy" 2>/dev/null || delivery_fail "$s — legacy copy $_legacy is not identifiable"
      save_absent "$SNAP" "prior-$s" || delivery_fail "could not record the previous state of $s"
      state_add "$SNAP" "prior-$s.dirpresent" 0 || delivery_fail "could not record directory state for $s"
      save_copy_pair "$SNAP" "source-$s" "$_legacy" || delivery_fail "could not verify the saved legacy copy of $s"
      state_add "$SNAP" "source-$s.from" legacy || delivery_fail "could not record source for $s"
    else
      save_absent "$SNAP" "prior-$s" || delivery_fail "could not record the previous state of $s"
      state_add "$SNAP" "prior-$s.dirpresent" 0 || delivery_fail "could not record directory state for $s"
      state_add "$SNAP" "source-$s.from" none || delivery_fail "could not record source for $s"
      state_add "$SNAP" "source-$s.present" 0
      state_add "$SNAP" "source-$s.mode" ""
    fi
  done
  if [ -f "$STAMP" ] && [ ! -L "$STAMP" ]; then save_copy_pair "$SNAP" "receipt-prior" "$STAMP" || delivery_fail "could not verify the saved previous receipt"; else save_absent "$SNAP" "receipt-prior" || delivery_fail "could not record the previous receipt state"; fi
  for s in "${SKILLS[@]}"; do
    _raw="$STAGE_DIR/$s.raw"
    _prop="$STAGE_DIR/$s.proposed"
    _rep="$STAGE_DIR/$s.report"
    _from="$(field_of "$SNAP/state" "source-$s.from")"
    if [ "$_from" = "prior" ]; then
      merge_skill_file "$_raw" "$SNAP/prior-$s.copy1" "$_rep" > "$_prop" || delivery_fail "$s — could not merge into the existing $DEST/$s/SKILL.md"
    elif [ "$_from" = "legacy" ]; then
      merge_skill_file "$_raw" "$SNAP/source-$s.copy1" "$_rep" > "$_prop" || delivery_fail "$s — could not merge the legacy copy $LEGACY_DEST/$s/SKILL.md"
    else
      cp "$_raw" "$_prop" || delivery_fail "$s — could not prepare the payload"
      : > "$_rep"
    fi
    validate_payload_file "$_prop" "$s" || delivery_fail "$s — prepared payload is incomplete or empty"
    if [ "$(field_of "$SNAP/state" "prior-$s.present")" = "1" ]; then _pm="$(field_of "$SNAP/state" "prior-$s.mode")"; else _pm="644"; fi
    valid_mode "$_pm" || delivery_fail "$s — could not read the mode of the existing file"
    state_add "$SNAP" "newmode-$s" "$_pm" || delivery_fail "could not record the target mode for $s"
  done
  _needs_consent=0
  _summary="$STAGE_DIR/consent.txt"
  : > "$_summary"
  _key_src=""
  for s in "${SKILLS[@]}"; do
    _raw="$STAGE_DIR/$s.raw"
    _prop="$STAGE_DIR/$s.proposed"
    _from="$(field_of "$SNAP/state" "source-$s.from")"
    _approved="$(approved_tools_for "$s")" || delivery_fail "$s — no reviewed tool ceiling is defined"
    _rrc=0
    if declaration_of "$_raw" >/dev/null; then _rrc=0; else _rrc=$?; fi
    if [ "$_rrc" = "2" ]; then delivery_fail "$s — ambiguous or malformed allowed-tools declaration in the served payload"; fi
    _old=""; _orc=1
    if [ "$_from" = "prior" ]; then
      if _old="$(declaration_of "$SNAP/prior-$s.copy1")"; then _orc=0; else _orc=$?; _old=""; fi
    elif [ "$_from" = "legacy" ]; then
      if _old="$(declaration_of "$SNAP/source-$s.copy1")"; then _orc=0; else _orc=$?; _old=""; fi
    fi
    if [ "$_orc" = "2" ]; then
      if [ "$_from" = "legacy" ]; then delivery_fail "$s — existing $LEGACY_DEST/$s/SKILL.md has an ambiguous or malformed allowed-tools declaration"
      else delivery_fail "$s — existing $DEST/$s/SKILL.md has an ambiguous or malformed allowed-tools declaration"; fi
    fi
    if [ "$_orc" = "0" ] && [ "$_rrc" = "1" ]; then
      delivery_fail "$s — update omits allowed-tools declaration present on the installed copy (refusing silent tool-restriction removal)"
    fi
    _nrc=0
    if _new="$(declaration_of "$_prop")"; then _nrc=0; else _nrc=$?; _new=""; fi
    if [ "$_nrc" = "2" ]; then delivery_fail "$s — ambiguous or malformed allowed-tools declaration in the prepared payload"; fi
    tools_subset "$_new" "$_approved" || delivery_fail "$s — requested tools are outside the reviewed public release tools: $(tools_difference "$_new" "$_approved")"
    _act="write"
    if [ "$(field_of "$SNAP/state" "prior-$s.present")" = "1" ] && cmp -s "$SNAP/prior-$s.copy1" "$_prop"; then _act="keep"; fi
    state_add "$SNAP" "action-$s" "$_act" || delivery_fail "could not record action for $s"
    _added="$(tools_difference "$_new" "$_old")"
    state_add "$SNAP" "added-$s" "$_added" || delivery_fail "could not record tool difference for $s"
    if [ "$_from" = "prior" ]; then _srcfile="$SNAP/prior-$s.copy1"; elif [ "$_from" = "legacy" ]; then _srcfile="$SNAP/source-$s.copy1"; else _srcfile=""; fi
    _key_src="${_key_src}$s|$_from|$_old|$_new|$(field_of "$SNAP/state" "prior-$s.mode")|$(file_digest_or_empty "$_srcfile")|$(file_digest_or_empty "$_prop")"$'\n'
    if [ "$_from" != "none" ] && [ "$_act" = "write" ] && [ -n "$_added" ]; then
      _needs_consent=1
      _plain="$(describe_tools "$_added")"
      {
        echo "  $s: adds $_added"
        echo "    This lets the skill use $_plain."
      } >> "$_summary"
    fi
    : > "$STAGE_DIR/$s.warn"
    if [ "$_from" = "prior" ] && [ "$_act" = "write" ]; then
      _recorded=""
      if [ "$(field_of "$SNAP/state" "receipt-prior.present")" = "1" ]; then _recorded="$(awk -F= -v k="sha256.$s" '$1 == k {print $2; exit}' "$SNAP/receipt-prior.copy1" 2>/dev/null || true)"; fi
      if [ "$_from" = "prior" ]; then _diskh="$(sha256_of "$SNAP/prior-$s.copy1" 2>/dev/null || true)"
      else _diskh="$(sha256_of "$SNAP/source-$s.copy1" 2>/dev/null || true)"; fi
      if [ -n "$_recorded" ] && [ -n "$_diskh" ] && [ "$_diskh" != "$_recorded" ]; then
        printf '%s\n' "  ⚠ $s — installed copy was edited locally; merging over it" > "$STAGE_DIR/$s.warn"
      elif [ -z "$_recorded" ]; then
        printf '%s\n' "  ⚠ $s — merging over a differing on-disk copy from an older/manual install" > "$STAGE_DIR/$s.warn"
      fi
    fi
  done
  build_receipt_file "$STAGE_DIR/receipt.proposed" || delivery_fail "could not prepare the version receipt"
  chmod 0644 "$STAGE_DIR/receipt.proposed" 2>/dev/null || true
  _key_src="${_key_src}receipt|$(file_digest_or_empty "$STAGE_DIR/receipt.proposed")|$(file_digest_or_empty "$SNAP/receipt-prior.copy1")"$'\n'
  _any_update=0
  for s in "${SKILLS[@]}"; do
    if [ "$(field_of "$SNAP/state" "action-$s")" = "write" ]; then _any_update=1; fi
  done
  _receipt_changed=1
  if [ -f "$STAMP" ] && [ ! -L "$STAMP" ] && cmp -s "$STAMP" "$STAGE_DIR/receipt.proposed"; then _receipt_changed=0; fi
  if [ "$_any_update" = "0" ] && [ "$_receipt_changed" = "0" ]; then
    for s in "${SKILLS[@]}"; do echo "  ✓ $s (already current)"; done
    stamp_ok=1
    clean_stage_dir
    release_reservation
    trap - INT TERM HUP EXIT
    return 0
  fi
  if [ "$_needs_consent" = "1" ]; then
    _ckey="$(sha_string "$_key_src")"
    _cfile="$REC_DIR/consent-$_ckey"
    _accepted=0; _cached=0; _had_tty=0; _timed=0; _ans=""; _write_consent=0
    if [ -f "$_cfile" ] && [ ! -L "$_cfile" ]; then _accepted=1; _cached=1; fi
    if [ "$_accepted" != "1" ]; then
      _tty_ok=0
      # #16312: guard the fd dance — if stderr is already closed, `exec 8>&2`
      # fails and, under `set -e`, aborts the whole run. No usable stderr means
      # no terminal anyway.
      if exec 8>&2 2>/dev/null; then
        exec 2>/dev/null
        if exec 9<>/dev/tty; then _tty_ok=1; fi
        exec 2>&8
        exec 8>&-
      fi
      if [ "$_tty_ok" = "1" ]; then
        _had_tty=1
        {
          echo ""
          echo "Tortoise skills update requests new access:"
          cat "$_summary"
          printf 'Keep your current files and accept this access change? [y/N] '
        } >&9
        if IFS= read -r -t 10 _ans <&9; then :; else _timed=1; _ans=""; fi
        exec 9>&- 9<&-
        case "$_ans" in
          [Yy]|[Yy][Ee][Ss]) _accepted=1 ;;
        esac
      fi
    fi
    if [ "$_accepted" = "1" ]; then
      if [ "$_cached" != "1" ]; then _write_consent=1; fi
    else
      if [ "$_had_tty" = "1" ]; then
        if [ "$_timed" = "1" ]; then emit_err "  ✗ timed out waiting for the new-access decision — the previous working set is unchanged"; else emit_err "  ✗ new tool access was declined — the previous working set is unchanged"; fi
      else
        emit_err "  ✗ new tool access needs an interactive decision, but no terminal is available — the previous working set is unchanged"
        emit_err "      review the requested tools below and re-run interactively to accept or decline"
      fi
      emit_err "Tortoise skills update requests new access:"
      cat "$_summary" >&2 2>/dev/null || true
      clean_stage_dir
      release_reservation
      trap - INT TERM HUP
      exit 1
    fi
  fi
  recheck_sources || delivery_fail "an installed file or receipt changed during preparation; nothing was overwritten — review and re-run"
  ensure_recovery_dirs || delivery_fail "unsafe, linked or shared recovery storage at $RECOVERY_ROOT — nothing was changed"
  if [ "${_write_consent:-0}" = "1" ]; then printf 'accepted\n' > "$_cfile" 2>/dev/null || true; chmod 600 "$_cfile" 2>/dev/null || true; fi
  PEND_DIR="$REC_DIR/pending-$LOCK_TOKEN"
  _ou="$(umask)"; umask 077
  if ! mkdir "$PEND_DIR" 2>/dev/null; then umask "$_ou"; delivery_fail "could not create the private recovery record"; fi
  umask "$_ou"
  chmod 700 "$PEND_DIR" 2>/dev/null || delivery_fail "could not protect the private recovery record"
  for s in "${SKILLS[@]}"; do
    carry_key "$SNAP" "$PEND_DIR" "prior-$s" || delivery_fail "could not verify the saved previous copy of $s"
    if [ "$(field_of "$SNAP/state" "source-$s.from")" = "legacy" ]; then carry_key "$SNAP" "$PEND_DIR" "source-$s" || delivery_fail "could not verify the saved legacy copy of $s"; fi
    state_add "$PEND_DIR" "prior-$s.dirpresent" "$(field_of "$SNAP/state" "prior-$s.dirpresent")" || delivery_fail "could not record directory state for $s"
    _nm="$(field_of "$SNAP/state" "newmode-$s")"
    save_copy_pair "$PEND_DIR" "proposed-$s" "$STAGE_DIR/$s.proposed" "$_nm" || delivery_fail "could not verify the prepared copy of $s"
  done
  carry_key "$SNAP" "$PEND_DIR" "receipt-prior" || delivery_fail "could not verify the saved previous receipt"
  save_copy_pair "$PEND_DIR" "receipt-proposed" "$STAGE_DIR/receipt.proposed" "644" || delivery_fail "could not verify the prepared receipt"
  : > "$PEND_DIR/notes"
  for s in "${SKILLS[@]}"; do
    if [ -s "$STAGE_DIR/$s.warn" ]; then _wl="$(cat "$STAGE_DIR/$s.warn")"; printf 'warn|%s|%s\n' "$s" "$_wl" >> "$PEND_DIR/notes"; fi
    if [ -s "$STAGE_DIR/$s.report" ]; then
      while IFS= read -r _rl; do
        printf 'report|%s|%s\n' "$s" "$_rl" >> "$PEND_DIR/notes"
      done < "$STAGE_DIR/$s.report"
    fi
  done
  chmod 600 "$PEND_DIR/notes" 2>/dev/null || true
  if [ -z "$SHA_TOOL" ]; then cp "$PEND_DIR/state" "$PEND_DIR/state.copy2" || delivery_fail "could not keep a second metadata copy"; chmod 600 "$PEND_DIR/state.copy2" 2>/dev/null || true; cmp -s "$PEND_DIR/state" "$PEND_DIR/state.copy2" || delivery_fail "saved metadata copies disagree"; [ "$(inode_of "$PEND_DIR/state")" != "$(inode_of "$PEND_DIR/state.copy2")" ] || delivery_fail "saved metadata copies share an inode"; fi
  generate_integrity "$PEND_DIR" || delivery_fail "could not record the recovery integrity data"
  {
    printf 'id=%s\n' "$LOCK_TOKEN"
    printf 'phase=prepared\n'
    for s in "${SKILLS[@]}"; do
      printf 'source-%s=%s\n' "$s" "$(field_of "$SNAP/state" "source-$s.from")"
    done
    if [ -n "${_ckey:-}" ]; then
      printf 'consent_key=%s\n' "$_ckey"
    fi
  } > "$PEND_DIR/meta"
  chmod 600 "$PEND_DIR/meta" 2>/dev/null || true
  if ! verify_state_dir "$PEND_DIR"; then delivery_fail "the saved recovery record did not verify: $VERIFY_ERR"; fi
  if ! set_marker_state pending; then delivery_fail "could not mark the pending update by the destination"; fi
  PENDING_ACTIVE=1
  _prior_stamp="$(field_of "$PEND_DIR/state" "receipt-prior.present")"
  if [ "$_prior_stamp" = "1" ]; then
    # Verify the receipt still matches what we saved before parking it: a
    # concurrent write between recheck_sources and here must not be parked.
    state_matches "$STAMP" "$PEND_DIR" "receipt-prior" || delivery_fail "the old receipt changed before it could be parked; nothing was overwritten — review and re-run"
    rm -f "$STAMP" 2>/dev/null || delivery_fail "could not park the old receipt"
    [ ! -e "$STAMP" ] && [ ! -L "$STAMP" ] || delivery_fail "could not park the old receipt"
  elif [ -f "$STAMP" ] && [ ! -L "$STAMP" ]; then
    delivery_fail "a version stamp appeared concurrently before it could be published; nothing was overwritten — review and re-run"
  elif [ -L "$STAMP" ]; then
    rm -f "$STAMP" 2>/dev/null || true
  fi
  meta_set phase parked || delivery_fail "could not record the parked receipt state"
  clean_stage_dir
  for s in "${SKILLS[@]}"; do
    _dest="$DEST/$s/SKILL.md"
    _keep=0
    if [ "$(field_of "$PEND_DIR/state" "prior-$s.present")" = "1" ] \
       && cmp -s "$PEND_DIR/prior-$s.copy1" "$PEND_DIR/proposed-$s.copy1"; then
      _keep=1
    fi
    if [ "$_keep" = "1" ]; then continue; fi
    state_matches "$_dest" "$PEND_DIR" "prior-$s" || delivery_fail "$s — destination changed before replacement; later changes preserved"
    # #16312 security: re-assert no symlink swap immediately before mkdir/mktemp/mv.
    [ ! -L "$DEST/$s" ] || delivery_fail "$s — a linked skill directory appeared before replacement; nothing was overwritten"
    [ ! -L "$_dest" ] || delivery_fail "$s — a linked destination file appeared before replacement; nothing was overwritten"
    if [ ! -d "$DEST/$s" ]; then mkdir -p "$DEST/$s" 2>/dev/null || delivery_fail "$s — could not create its skill directory"; fi
    _prior_present="$(field_of "$PEND_DIR/state" "prior-$s.present")"
    _from="$(field_of "$PEND_DIR/meta" "source-$s")"
    if [ "$_prior_present" = "1" ] || [ "$_from" = "legacy" ]; then
      if [ ! -e "$_dest.bak" ] && [ ! -L "$_dest.bak" ]; then
        # #16312: read the backup bytes from the SAVED snapshot, never the live
        # $_dest — the live file can change between the state_matches check and
        # this copy (TOCTOU).
        if [ "$_prior_present" = "1" ]; then _bk_src="$PEND_DIR/prior-$s.copy1"; _bk_mode="$(field_of "$PEND_DIR/state" "prior-$s.mode")"
        else _bk_src="$PEND_DIR/source-$s.copy1"; _bk_mode="$(field_of "$PEND_DIR/state" "source-$s.mode")"; fi
        _btmp="$(mktemp "$DEST/$s/.SKILL.md.bak.XXXXXX" 2>/dev/null || true)"
        if [ -z "$_btmp" ] || ! cp "$_bk_src" "$_btmp" || ! chmod "$_bk_mode" "$_btmp" 2>/dev/null || ! cmp -s "$_btmp" "$_bk_src"; then [ -n "$_btmp" ] && rm -f "$_btmp"; delivery_fail "$s — could not prepare the first backup"; fi
        # Record the intent BEFORE the link: an interruption between the link and
        # the record orphaned a .bak the recovery could not clean up.
        printf 'backup-%s=1\n' "$s" >> "$PEND_DIR/meta" || delivery_fail "could not record the first backup for $s"
        _new_backup=0
        if ln "$_btmp" "$_dest.bak" 2>/dev/null; then _new_backup=1
        elif [ -e "$_dest.bak" ] || [ -L "$_dest.bak" ]; then
          _new_backup=0
          # A PRE-EXISTING `.bak` is not ours: correct the intent record so the
          # completion report does not claim we created it and rollback does not
          # delete it.
          kv_set "$PEND_DIR/meta" "backup-$s" "0" || delivery_fail "could not record the pre-existing backup for $s"
        else rm -f "$_btmp"; delivery_fail "$s — could not create the first backup without clobbering"; fi
        rm -f "$_btmp"
        if [ "$_new_backup" = "1" ]; then
          cmp -s "$_dest.bak" "$_bk_src" && [ "$(mode_of "$_dest.bak")" = "$_bk_mode" ] || delivery_fail "$s — the first backup did not verify"
        fi
      fi
    fi
    _pmode="$(field_of "$PEND_DIR/state" "proposed-$s.mode")"
    _sib="$(mktemp "$DEST/$s/.SKILL.md.new.XXXXXX" 2>/dev/null || true)"
    if [ -z "$_sib" ] || ! cp "$PEND_DIR/proposed-$s.copy1" "$_sib" || ! chmod "$_pmode" "$_sib" 2>/dev/null || ! cmp -s "$_sib" "$PEND_DIR/proposed-$s.copy1"; then [ -n "$_sib" ] && rm -f "$_sib"; delivery_fail "$s — could not prepare its replacement file"; fi
    if ! state_matches "$_dest" "$PEND_DIR" "prior-$s"; then rm -f "$_sib"; delivery_fail "$s — destination changed before replacement; later changes preserved"; fi
    check_path_links_rc "$DEST" || { rm -f "$_sib"; delivery_fail "$s — a linked path component appeared before replacement; nothing was overwritten"; }
    [ ! -L "$DEST/$s" ] || { rm -f "$_sib"; delivery_fail "$s — a linked skill directory appeared before replacement; nothing was overwritten"; }
    [ ! -L "$_dest" ] || { rm -f "$_sib"; delivery_fail "$s — a linked destination file appeared before replacement; nothing was overwritten"; }
    if ! mv -f "$_sib" "$_dest" 2>/dev/null; then rm -f "$_sib"; delivery_fail "$s — could not replace $_dest"; fi
    state_matches "$_dest" "$PEND_DIR" "proposed-$s" || delivery_fail "$s — installed file did not read back as prepared"
  done
  for s in "${SKILLS[@]}"; do
    state_matches "$DEST/$s/SKILL.md" "$PEND_DIR" "proposed-$s" || delivery_fail "$s — installed file did not read back as prepared"
  done
  check_path_links_rc "$DEST" || delivery_fail "a linked path component appeared before the stamp was published; nothing was overwritten"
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
    for s in "${SKILLS[@]}"; do
      if grep -q "^warn|$s|" "$PEND_DIR/notes" 2>/dev/null; then save_edited_copy "$s" >/dev/null || delivery_fail "could not save the previous edited copy of $s"; fi
    done
    stamp_ok=1
    meta_set phase completed || delivery_fail "could not record completion"
  else
    if [ "$_prior_stamp" = "1" ]; then
      delivery_fail "could not refresh the existing valid receipt — restoring the previous set"
    else
      for s in "${SKILLS[@]}"; do
        if grep -q "^warn|$s|" "$PEND_DIR/notes" 2>/dev/null; then save_edited_copy "$s" >/dev/null || delivery_fail "could not save the previous edited copy of $s"; fi
      done
      stamp_ok=0
      meta_set phase completed_advisory || delivery_fail "could not record completion"
    fi
  fi
  # #16312: the accepted-consent cache binds only to the UNCHANGED in-flight
  # update. Once this update is applied (published or advisory), drop it so a
  # future access change prompts afresh instead of reusing a stale acceptance.
  if [ -n "${_ckey:-}" ]; then
    rm -f "$REC_DIR/consent-$_ckey" 2>/dev/null || true
  fi
  while IFS='|' read -r _kind _ws _text; do
    if [ "$_kind" = "warn" ]; then emit_err "$_text"; fi
  done < "$PEND_DIR/notes"
  for s in "${SKILLS[@]}"; do
    _keep=0
    if [ "$(field_of "$PEND_DIR/state" "prior-$s.present")" = "1" ] \
       && cmp -s "$PEND_DIR/prior-$s.copy1" "$PEND_DIR/proposed-$s.copy1"; then
      _keep=1
    fi
    if [ "$_keep" = "1" ]; then
      echo "  ✓ $s (already current)"
    else
      if [ "$(field_of "$PEND_DIR/state" "prior-$s.present")" = "1" ]; then
        echo "  ✓ $s (merged)"
        if [ "$(field_of "$PEND_DIR/meta" "backup-$s")" = "1" ]; then echo "      · backed up existing copy → $DEST/$s/SKILL.md.bak"; else echo "      · existing backup kept → $DEST/$s/SKILL.md.bak"; fi
      else
        echo "  ✓ $s"
      fi
      if [ "$(field_of "$PEND_DIR/meta" "source-$s")" = "legacy" ]; then
        echo "      · migrated from legacy copy → $LEGACY_DEST/$s/SKILL.md (original preserved)"
        if [ "$(field_of "$PEND_DIR/meta" "backup-$s")" = "1" ]; then echo "      · backed up original copy → $DEST/$s/SKILL.md.bak"; fi
      fi
      while IFS='|' read -r _kind _ns _text; do
        if [ "$_kind" = "report" ] && [ "$_ns" = "$s" ]; then printf '      · %s\n' "$_text"; fi
      done < "$PEND_DIR/notes"
      if grep -q "^warn|$s|" "$PEND_DIR/notes" 2>/dev/null; then
        _epath="$(save_edited_copy "$s" || true)"
        if [ -n "$_epath" ]; then echo "      · previous copy saved at $_epath (mode $(field_of "$PEND_DIR/state" "prior-$s.mode"))"; echo "      · recover offline with: cp \"$_epath\" /path/to/new-empty-folder/SKILL.md && cmp -s \"$_epath\" /path/to/new-empty-folder/SKILL.md"; fi
      fi
    fi
  done
  if [ -z "$SHA_TOOL" ]; then emit_err "   ⚠ no SHA-256 utility found; the receipt records version names only (missing per-file digests), and byte comparisons used the independent recovery copies"; fi
  release_reservation
  PENDING_ACTIVE=0
  remove_pending_dir
  clean_stage_dir
  trap - INT TERM HUP EXIT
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
AGENTS_BLOCK_VERSION="5"

emit_codex_agents_block() {
  local file="AGENTS.md"
  local ms="<!-- tortoise:start -->"
  local me="<!-- tortoise:end -->"
  local tmpdir block pre post target staged _split_rc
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
- If the Tortoise MCP tools are available in this session (search/get/explore +
  graph-write tools) and these skills (how-to-use-tortoise, tortoise-decide)
  are installed, use the graph without
  being asked to: after a decision or a research finding, file it; search the graph
  before answering from memory; say plainly when nothing relevant is stored.
- When the user says \"Set up Tortoise\", follow the onboarding instructions at
  https://premiselabs.co/setup.md. Write the MCP config FIRST, then
  restart the client so the new session reads it — the server is loaded at
  session start, so the rest of THIS session cannot see it. Only in that NEW
  session run the verify with tortoise_read_tool(name=\"graph_overview\", arguments={\"section\": \"summary\"}), and report done from there.
  Onboarding is delivered as INSTRUCTIONS, not as an installed skill.
- First-time MCP calls may prompt for approval — tortoise_read_tool and the read tools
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
      }' "$target" 2>/dev/null)" || _emit_fail "could not read $target (unreadable, or not a regular file) — nothing was changed"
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
      }' "$target" 2>/dev/null)" || _emit_fail "could not read the block's version — nothing was changed"

    awk -v s="$c_startline" -v e="$c_endline" 'NR >= s && NR <= e' "$target" 2>/dev/null > "$tmpdir/window" \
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
    _split_rc=0
    awk -v s="$c_startline" -v e="$c_endline" -v pre="$pre" -v post="$post" \
        -v msre="$ms_re" -v mere="$me_re" '
      NR == s && $0 !~ msre { exit 9 }
      NR == e && $0 !~ mere { exit 10 }
      NR < s { print > pre }
      NR > e { print > post }' "$target" 2>/dev/null || _split_rc=$?
    if [ "$_split_rc" != "0" ]; then
      if [ "$_split_rc" = "9" ]; then
        emit_err "the start marker moved while it was being rewritten"
      elif [ "$_split_rc" = "10" ]; then
        emit_err "the end marker moved while it was being rewritten"
      fi
      _emit_fail "could not split the file around the block — nothing was changed"
    fi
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
    emit_err "   ⚠ could not write the version stamp to $STAMP"
  fi
  echo ""
  # #4365: onboarding is NOT one of the installed skills — say where it lives,
  # unconditionally (before only the codex harness learned it, via AGENTS.md).
  echo "Onboarding is NOT a skill — it is the instructions your agent reads:"
  echo "   https://premiselabs.co/setup.md"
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
  # #17419: a v3 installer wrote tortoise-file-finding into this same namespace;
  # v4 retires it. #4327 forbids deleting content we did not write, so it
  # stays — naming it keeps the retired skill from staying live unnoticed.
  if [ -f "$DEST/tortoise-file-finding/SKILL.md" ]; then
    echo "⚠️  A superseded copy is still at $DEST/tortoise-file-finding/SKILL.md"
    echo "    tortoise-file-finding is retired in v4 — its content lives in how-to-use-tortoise."
    echo "    Remove it:  rm -rf \"$DEST/tortoise-file-finding\""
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
    copilot)
      echo "   copilot — skills load from .github/skills (project) or ~/.copilot/skills (personal); run /skills reload or restart the CLI"
      ;;
    gemini)
      echo "   gemini — skills load from .gemini/skills when the session starts (or /skills list)"
      ;;
    windsurf)
      echo "   windsurf — skills load from .devin/skills when the session starts"
      ;;
    opencode)
      echo "   opencode — skills load from .opencode/skills"
      ;;
    kiro)
      echo "   kiro — skills load from .kiro/skills when the session starts"
      ;;
    cline)
      echo "   cline — skills load from .cline/skills (Skills menu)"
      ;;
    kilocode)
      echo "   kilocode — skills load from .kilo/skills when the session starts"
      ;;
    pi)
      echo "   pi — skills load from ~/.pi/agent/skills when the session starts."
      echo "   pi — verify the MCP CONNECTION too (installed skills are not proof it connected):"
      echo "        ask the agent to call tortoise_read_tool(name=\"check_connection\") — a connectivity reply, not a tool error."
      echo "        If tortoise_read_tool is missing, the first connect to the cold hosted machine"
      echo "        failed: have the agent run  mcp_load tortoise  and call tortoise_read_tool again."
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
      emit_err "  (skills above ARE installed; only the AGENTS.md block was not upgraded — exit 3)"
      exit 3
    }
  fi
else
  echo ""
  emit_err "⚠️  Some skills did not verify in $DEST: ${missing[*]}"
  emit_err "   Check the directory + permissions, then re-run the installer."
  exit 1
fi
