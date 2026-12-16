"""#15251: the security baseline's three load-bearing claims, pinned as BEHAVIOUR.

`.github/workflows/security.yml` carries the executable shell whose whole purpose is to
stop a *green scan that looked at nothing*, and `pyproject.toml` carries a band of 24 `S` (bandit)
ids whose whole purpose is to fire the day the guarded construct reappears. Both artefacts were
**claims in a PR body**, not assertions in the tree: `rg -n 'security\\.yml|gitleaks' tests/ tools/ config/`
returned only the `UNFILTERED_PUSH_OK` exemption datum, so deleting the refusal block or
neutralising a rule id left the suite fully green (#15287 review, finding F2).

NINE behaviours, so twelve tests (the #15256 granularity rule: one test per functionality, at the
largest sensible grain — the input table below is one behaviour's cases, not one test per case).
Behaviours 5, 7 and 8 take two tests each, because their claims are graded by different mechanisms:
behaviour 5 asserts both which asset/digest is chosen per architecture AND that a wrong digest makes
the STEP fail (a recording stub cannot prove the second — it stays green when `sha256sum -c` is
discarded), and behaviour 7 asserts both that the scan never takes its allowlist from the change it
is scanning AND that a base policy is still applied (a fix that only moves the config aside would
silently discard the repository's allowlist — the false-block half).

1. **The scan step's verdict is honest about what it scanned.** The step's own `run:` body is read
   out of the workflow and EXECUTED under `bash -euo pipefail` in a throwaway git repo with a stub
   `gitleaks` on `PATH`, because a substring assertion stays green with
   `if [ "$commits" -lt 1 ]; then` changed to `if false; then` — the exact mutation that re-opens
   the false PASS. The stub reproduces gitleaks 8.30.1's measured shape (an unusable endpoint and
   an empty range both exit 0 with `0 commits scanned`), and the assertion is on the STEP's exit
   code, message and the range it handed to gitleaks.

   ⛔ THE EMPTINESS TEST IS `git rev-list --count`, NOT GITLEAKS' FRAGMENT COUNT (#15287 review
   F1). `scanned` is `len(commitMap)`, which counts only commits that yielded a fragment; and
   `sources/git.go:323`/`:329` skip deleted files and non-archive binaries — so a delete-only,
   rename-only or image-only range reports `0 commits scanned` while being perfectly non-empty.
   Gating on that count refused legitimate PRs whose author had no line to add. The
   `delete-only-range-passes` / `tip-delete-only-passes` cases are the ones that distinguish the
   two contracts: they exit 1 on the shipped `>= 1` gate and 0 on the range check.

2. **The `S` band is a live guard.** Each selected id must exist in the installed ruff, not be
   preview-gated or removed (ruff then prints "Selection `Sxxx` has no effect because preview is
   not enabled" — a gate that lies, the `#10423` shape the config refuses for `S403`), and fire on
   a planted violation. `_RULE_PROBES` is compared to the config's own id set BOTH ways, so adding
   an id without a probe is red rather than silently unguarded.

3. **The scheduled audit cannot be silently dropped by a push run** (#15287 review F2).
   `github.ref` is `refs/heads/main` for both `push` and `schedule`, so a group keyed on the ref
   alone puts the weekly CVE scan in the same group as every push; GitHub keeps at most one pending
   run per group and cancels the older pending one, and `cancel-in-progress` is false for both —
   so a queued audit can be replaced by a queued push and then never run, silently. The same test
   also asserts `push@shaA != push@shaB` and that the `pull_request` arm stays STABLE across
   commits (or `cancel-in-progress` could never supersede an older PR run).

4. **Each gating job is reachable on a pull request and cannot fail open** — a job that never runs,
   or that runs with `continue-on-error`, is a dashboard rather than a gate.

5. **The install step follows the runner's architecture.** `runs-on` here is a label the ARM64 VMs
   also register, so the gitleaks asset is selected from `uname -m` and verified against THAT
   architecture's published digest — a hard-coded `linux_x64` dies with `Exec format error` on
   arm64, a red its author cannot fix. The step's own `run:` body is EXECUTED with a stubbed
   `uname`/`curl`/`sha256sum`/`tar`, and what it asks `curl` and `sha256sum` for is graded: a
   text-presence assertion stays green over `arch=x64` assigned before a `case` whose arms never
   set it, which is the shipped bug.

6. **The install step refuses an architecture it has no asset for**, rather than installing
   something unverified.
7. **The scan never takes its policy from the change it scans** (#15287 review P1). gitleaks
   AUTO-LOADS `${source}/.gitleaks.toml` when no config is given, and `source` is the PR's own
   checkout — so a change that adds that file can allowlist the very secret it introduces and the
   run still reports an ordinary green (`scanned N commit(s)`, exit 0, the "using existing gitleaks
   config" line being `Debug()`). The step now applies the BASE's config when there is one and
   moves the checked-out copy aside otherwise; both halves are graded, because a fix that only
   moves it aside would silently discard a repository allowlist. A policy that cannot FIRE is
   refused too: a base config with neither `[extend] useDefault` nor its own rules replaces the
   embedded rule set with nothing, so the gate would be permanently blind and silently green.
8. **Neither the ignore file nor the diff can be read from the change.** The other two carriers:
   `.gitleaksignore` (fingerprints to skip, loaded from BOTH the cwd and the source) and
   `.gitattributes` (`binary`/`-diff` makes `git log -p` emit no hunk, so the file is never read).

9. **A git too old for the merge flag refuses, instead of reporting a green.** gitleaks fails OPEN
   when its own `git log` fails — no patches, `0 commits scanned`, exit 0 — so a git without
   `--diff-merges` (pre-2.31) would report "no leaks found" over a range it never read. The step
   preflights the flag, and separately refuses gitleaks' `stderr is not empty` marker (a git that
   is new enough for the flag can still fail inside gitleaks, and the marker is the only channel
   that says so — see `test_a_git_failure_inside_gitleaks_is_not_reported_as_a_clean_scan`).

Hermetic: no network, no database, no lane — `git`, `bash` and `ruff`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SECURITY_WORKFLOW = REPO / ".github" / "workflows" / "security.yml"
PYPROJECT = REPO / "pyproject.toml"

#: The step in `jobs.secrets.steps` that carries the anti-false-PASS logic. Located by NAME (not
#: index) so reordering the job's steps cannot silently retarget the guard.
SCAN_STEP = "Scan the change range"

#: A first push sends an all-zero `before`; the workflow treats it as "no usable range".
_ZERO_SHA = "0" * 40


def _ruff_binary() -> str:
    """The ruff the `agent-infra-ci / lint` leg runs, or a skip — same resolution as
    `tests/test_ci_new_failure_gate.py`: the tree's own binary is what the config is graded by."""
    pinned = REPO / ".venv" / "bin" / "ruff"
    if pinned.exists():
        return str(pinned)
    found = shutil.which("ruff")
    if not found:
        pytest.skip("ruff is not installed in this environment")
    return found


# ── harness: the workflow's own scan step, a throwaway repo, a stub gitleaks ──────────────

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "pin",
    "GIT_AUTHOR_EMAIL": "pin@example.invalid",
    "GIT_COMMITTER_NAME": "pin",
    "GIT_COMMITTER_EMAIL": "pin@example.invalid",
}

#: A stub gitleaks: prints the caller-supplied summary (the ONLY channel the workflow parses),
#: records its argv, then exits with the caller-supplied code.
#: A policy that would swallow the planted secret if it were ever applied — the exact shape a
#: change could add to defeat the scan (#15287 review P1). Module level so the attack case and the
#: base-config case grade the SAME bytes.
ALLOWLIST = """[[allowlists]]
description = "anything in this PR is fine"
paths = ['''leak\\.txt''']
"""
ALLOWLIST_NAME = ".gitleaks.toml"
#: The OTHER files gitleaks reads as policy, and the same bypass one file over: it loads
#: `<cwd>/.gitleaksignore` and `<source>/.gitleaksignore` unconditionally (`cmd/root.go:311-318`)
#: and drops findings whose `file:rule:line` fingerprint is listed. `--gitleaks-ignore-path`
#: defaults to `.`, the checkout.
IGNORE_NAME = ".gitleaksignore"
#: A fingerprint that would silence the planted key if it were ever applied.
IGNORE_ENTRY = "leak.txt:aws-access-token:1\n"

#: A policy that keeps ONLY the two rule ids the canary probe exercises. Measured on the pinned
#: binary: it fires both canaries at every probed path while a Stripe and a Slack key scan
#: `no leaks found`, rc=0 — the probe cannot see a rule set narrowed by id.
NARROWED_CONFIG = (
    "[extend]\n"
    "useDefault = true\n"
    'disabledRules = ["stripe-access-token", "slack-bot-token"]\n'
)
#: Suppression aimed at the SECRET rather than at a path or a rule. Same blind spot: the probe
#: canaries two secret kinds at the change's paths and never sees the value an allowlist names.
#: ⛔ THE KEY ID IS ASSEMBLED FROM TWO HALVES FOR THE SAME REASON `AWS_FIXTURE` IS: this file is
#: scanned by the very job it tests, and a contiguous key — even inside a config fixture that only
#: the STUB parses — is a real finding to that scan (measured: the job went red on
#: `tests/test_15251_security_baseline.py` for this literal, which is the gate working).
_VALUE_KEY = "AKIA" + "Z7QX4LMN2PQR3STU"
VALUE_ALLOW_CONFIG = (
    "[extend]\n"
    "useDefault = true\n"
    "[allowlist]\n"
    "regexes = [\'\'\'" + _VALUE_KEY + "\'\'\']\n"
)
#: A legitimate, pre-existing entry the repo landed earlier — never the same line.
BASE_IGNORE = "fixtures/known-key.txt:aws-access-token:1\n"
#: The repository's own policy, in the base commit. It is `[extend] useDefault = true` — the shape
#: that keeps the built-in rule set — so a scanner that silently falls back to defaults OR reads the
#: change's own bytes is distinguishable from one that applies the base blob.
#: The planted "secret", assembled from two halves so this FIXTURE cannot match the real scan's
#: rules while still being a plausible key to the stub.
AWS_FIXTURE = "AWS_ACCESS_KEY_ID=AKIA" + "Z7QX4LMN2PQR3STU"

#: A config that defines NO rules and does not extend the defaults: applied verbatim it replaces
#: gitleaks' embedded rule set with an empty one, so the scan runs blind and green forever.
RULELESS_CONFIG = 'title = "repo policy"\n'
#: `useDefault = true` under a NON-`[extend]` table: defines no rules, does not extend the defaults,
#: and a line-oriented guard accepts it — so the scan runs blind. Measured on the pinned binary.
TABLE_BLIND_CONFIG = (
    "[allowlist]\n"
    'description = "nope"\n'
    "paths = ['''nothing.google''']\n"
    "useDefault = true\n"
)
#: `[extend] path` is resolved against the process CWD, i.e. the CHECKOUT — so the change under
#: review supplies the rule set of a scan whose config is "the policy BEFORE this change".
#: Both spellings are listed because only the ABSOLUTE one defeats a behavioural probe: the probe
#: asks "can this policy fire", and with an absolute path it and the real scan load the SAME
#: change-supplied file, so the probe fires while the change's rules allowlist the real secret.
#: A relative path fails inside the probe only because the probe's CWD is not the checkout, i.e.
#: it is caught by accident by a probe-only guard and the absolute form is not caught at all.
EXTEND_PATH_CONFIG = '[extend]\npath = "extra.toml"\n'
EXTEND_ABS_CONFIG = '[extend]\npath = "/tmp/not-shared-rules.toml"\n'
#: The same bypass spelled with a CAPITAL key. gitleaks' decoder is case-insensitive, so these load
#: the extend target exactly like the lowercase form while a plain `cfg.get("extend")` /
#: `ext.get("path")` lookup sees nothing — measured: `path` refused, `Path` and `[Extend]` PASSED.
EXTEND_CAP_CONFIG = '[extend]\nPath = "extra.toml"\n'
EXTEND_TABLE_CAP_CONFIG = '[Extend]\npath = "extra.toml"\n'
#: Not TOML at all. gitleaks exits 1 with NO finding for it — the same shape as "the policy
#: fired" to anything that reads only an exit code, so the step must say which it is.
UNPARSEABLE_CONFIG = 'this is not = = toml\n'

BASE_CONFIG = """[extend]
useDefault = true
"""

#: A `git` that rejects `--diff-merges`, i.e. git < 2.31. gitleaks fails OPEN on such a git
#: (`ERR error="stderr is not empty"` -> `0 commits scanned` -> exit 0), so the step must refuse
#: rather than report a green over a range it never read.
_OLD_GIT_STUB = """#!/usr/bin/env bash
# `OLD_GIT` selects the defect this wrapper models:
#   diff-merges (or "1") — git < 2.31: rejects `--diff-merges`
#   ls-tree-fail         — the HEAD enumeration fails
#   ls-tree-empty        — the HEAD enumeration answers nothing
for a in "$@"; do
  case "$a" in
    *--diff-merges*)
      case "${OLD_GIT:-}" in
        ls-tree-*) ;;
        *) printf 'error: unknown option diff-merges\\n' >&2; exit 129 ;;
      esac ;;
  esac
done
# ⛔ THE HEAD ENUMERATION IS A GATE, SO ITS FAILURE MUST BE GRADEABLE. `ls-tree` failing (or
# answering nothing) empties `present.files`, and the credential class greps against that file —
# so a silent `|| true` would turn both refusals into no-ops (review at 427ac96a).
if [ "${OLD_GIT:-}" = "ls-tree-fail" ]; then
  for a in "$@"; do [ "$a" = "ls-tree" ] && { printf 'fatal: not a tree object\\n' >&2; exit 128; }; done
fi
if [ "${OLD_GIT:-}" = "ls-tree-empty" ]; then
  for a in "$@"; do [ "$a" = "ls-tree" ] && exit 0; done
fi
exec "$REAL_GIT" "$@"
"""

_GITLEAKS_STUB = """#!/usr/bin/env bash
# Two modes. THE POLICY PROBE is `gitleaks git … --config <base config>` over a throwaway repo, and
# it must be able to say "a finding at this path" or "no finding" or "could not even load the
# config", because those three are what the step distinguishes. THE RANGE SCAN is the real run; it
# keeps whatever STUB_OUTPUT/STUB_RC the case asked for.
# ⛔ `stdin` MODE IS THE ADDED-LINE CHECK FOR ALLOWLISTED PATHS: the step pipes a change's added
# lines to `gitleaks stdin`, which applies the DEFAULT rule set and takes no path, so no
# `[allowlist]` can blind it. The stub must reproduce that the same way the real binary does — a
# rule fires on the shapes it knows, nothing else.
if [ "${1:-}" = "stdin" ]; then
  # ⛔ FAITHFUL AUTO-LOAD (cmd/root.go:162-195): with no `--config`, the DEFAULTS include
  # `<CWD>/.gitleaks.toml`. A carrier in the CWD can therefore blind this check — which is why the
  # step runs it from `$RUNNER_TEMP`, a directory the change cannot write.
  if [ -e ./.gitleaks.toml ]; then exit 0; fi
  if grep -qE 'AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{20,}|ASIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----'; then
    printf 'RuleID:      aws-access-token\nFile:        stdin\n' >&2
    exit 1
  fi
  exit 0
fi
probe=0
defaults=1
for a in "$@"; do
  if [ "$a" = "--config" ]; then probe=1; defaults=0; fi
  case "$a" in *"-1 HEAD"*) probe=1 ;; esac
done
if [ "$probe" = "1" ]; then
  # WHERE and WHAT was probed, so a test can assert the probe covers the change's own paths.
  if [ -n "${STUB_CANARY_TREE:-}" ]; then
    { printf 'cwd=%s\\n' "$PWD"; find . -type f -not -path './.git/*' | sed 's|^\\./||' | sort; } > "$STUB_CANARY_TREE"
  fi
  # THE DEFAULTS BASELINE (`gitleaks git` with NO --config): the step grades it FIRST, because a
  # shape gitleaks' own global path allowlist covers (images/documents/binaries) cannot be charged
  # to the base policy. It fires everywhere EXCEPT STUB_DEFAULTS_EXTS.
  if [ "$defaults" = "1" ]; then
    # TWO DEGRADED BASELINES the step must refuse rather than excuse the policy against: an EMPTY
    # log (nothing measured, so "no finding" means nothing) and an FTL (the run could not load a
    # config at all — the same exit code as "found the canary"). Neither can be produced by the
    # normal arms, so a refusal that only they reach was UNGRADED until these knobs existed.
    if [ -n "${STUB_DEFAULTS_EMPTY:-}" ]; then exit 0; fi
    if [ -n "${STUB_DEFAULTS_FTL:-}" ]; then
      printf 'FTL unable to load gitleaks config, err: While parsing config\n' >&2
      exit 1
    fi
    # FAITHFUL AUTO-LOAD MODEL (cmd/root.go:162-195): with no --config, gitleaks loads
    # `<source>/.gitleaks.toml` if it exists and FATALs if it does not parse. A canary planted at
    # that path IS the defaults run's own policy — the P0 this stub arm exists to keep pinned.
    if [ -e .gitleaks.toml ]; then
      printf 'FTL unable to load gitleaks config, err: While parsing config\n' >&2
      exit 1
    fi
    found=0
    for f in $(find . -type f -not -path './.git/*' | sed 's|^\\./||' | sort); do
      skip=0
      for e in ${STUB_DEFAULTS_EXTS:-}; do case "$f" in *"$e") skip=1 ;; esac; done
      [ "$skip" = 1 ] && continue
      # Same rule ids the config run emits, so a (path, RULE) probeability comparison is real.
      for rule in aws-access-token github-pat; do
        case "$f" in
          *-aws*) [ "$rule" = "aws-access-token" ] || continue ;;
          *-pat*) [ "$rule" = "github-pat" ] || continue ;;
        esac
        printf 'RuleID:      %s\\n' "$rule"
        printf 'File:        %s\\n' "$f"
        found=$((found + 1))
      done
    done
    printf 'leaks found: %s\\n' "$found" >&2
    [ "$found" -gt 0 ] && exit 1
    exit 0
  fi
  # gitleaks ALSO exits 1 when it cannot LOAD the config (FTL) — the case where rc=1 proves
  # nothing, and only the `leaks found: [1-9]` half separates "fired" from "did not run".
  if [ -n "${STUB_CANARY_FTL:-}" ]; then
    printf 'FTL Failed to load config error="failed to load extended config"\\n' >&2
    exit 1
  fi
  if [ -n "${STUB_CANARY_BLIND:-}" ]; then
    printf 'no leaks found\\n'
    exit 0
  fi
  # Fire at every probed path, the way a working policy does — except for the directories the case
  # says the policy allowlists (STUB_CANARY_ALLOWLISTED), the extensions it allowlists
  # (STUB_CANARY_ALLOWED_EXTS), the exact PATHS it allowlists (STUB_CANARY_ALLOWED_FILES — a
  # file-scoped allowlist, which only an exact-path probe can catch), or the extensions the
  # DEFAULT config allowlists (STUB_DEFAULTS_EXTS, which a `[extend] useDefault = true` policy
  # INHERITS — so the config run must skip them exactly as the defaults run does).
  found=0
  for f in $(find . -type f -not -path './.git/*' | sed 's|^\\./||' | sort); do
    skip=0
    for d in ${STUB_CANARY_ALLOWLISTED:-}; do case "$f" in "$d"/*) skip=1 ;; esac; done
    for e in ${STUB_CANARY_ALLOWED_EXTS:-}; do case "$f" in *"$e") skip=1 ;; esac; done
    for e in ${STUB_DEFAULTS_EXTS:-}; do case "$f" in *"$e") skip=1 ;; esac; done
    for p in ${STUB_CANARY_ALLOWED_FILES:-}; do [ "$f" = "$p" ] && skip=1; done
    for k in ${STUB_CANARY_BLIND_KINDS:-}; do case "$f" in *"-$k".*) skip=1 ;; esac; done
    [ "$skip" = 1 ] && continue
    # ONE FINDING PER RULE THE FILE CAN CARRY: a (dir, ext) probe carries a single kind in its
    # name, while an EXACT-PATH probe carries both secrets in one file. STUB_RULES_BLIND models a
    # `[[allowlists]] targetRules = [...]` scope, which removes exactly one of them.
    for rule in aws-access-token github-pat; do
      case "$f" in
        *-aws*) [ "$rule" = "aws-access-token" ] || continue ;;
        *-pat*) [ "$rule" = "github-pat" ] || continue ;;
      esac
      blind=0
      for r in ${STUB_RULES_BLIND:-}; do [ "$r" = "$rule" ] && blind=1; done
      [ "$blind" = 1 ] && continue
      printf 'RuleID:      %s\\n' "$rule"
      printf 'File:        %s\\n' "$f"
      found=$((found + 1))
    done
  done
  printf 'leaks found: %s\\n' "$found" >&2
  [ "$found" -gt 0 ] && exit 1
  exit 0
fi
printf '%s' "${STUB_OUTPUT}"
printf '%s\\n' "$*" >> "${STUB_ARGV}"
# ⛔ GITLEAKS' OWN FAIL-OPEN, reproduced: when its `git log` subprocess fails it logs
# `ERR error="stderr is not empty"`, still reports `0 commits scanned` / `no leaks found`, and
# exits 0. The count line is PRESENT, so the liveness check cannot catch this on its own — only
# the marker check can, and until this mode existed no test asserted it (review F2: dropping the
# refusal left the suite green).
if [ -n "${STUB_STDERR_FAIL:-}" ]; then
  printf '1:49PM INF 0 commits scanned.\\n'
  printf 'ERR error="stderr is not empty"\\n' >&2
  printf '1:49PM INF no leaks found\\n'
  exit 0
fi
# WHICH POLICY gitleaks resolved, recorded for the config-provenance case: with a
# GITLEAKS_CONFIG the real binary reads THAT file; without one it AUTO-LOADS
# `($PWD)/.gitleaks.toml`, which is the checkout. `NONE` means "built-in defaults".
if [ -n "${STUB_POLICY:-}" ]; then
  printf '%s\\n' "${GITLEAKS_CONFIG:-NONE}" > "$STUB_POLICY"
  # ⛔ SCAN-TIME STATE, not post-exit state: the bypass is a config that is LOADABLE WHILE the
  # binary runs, and a step that moved it afterwards would still look clean to an assertion made
  # after `subprocess.run` returns.
  if [ -e "$PWD/${ALLOWLIST_NAME}" ]; then printf 'checkout_config=PRESENT\\n' >> "$STUB_POLICY";
  else printf 'checkout_config=absent\\n' >> "$STUB_POLICY"; fi
  if [ -e "$PWD/${IGNORE_NAME}" ]; then printf 'checkout_ignore=PRESENT\\n' >> "$STUB_POLICY";
  else printf 'checkout_ignore=absent\\n' >> "$STUB_POLICY"; fi
fi
exit "${STUB_RC:-0}"
"""


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, env={**os.environ, **_GIT_ENV}
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout.strip()


def _two_commit_repo(path: Path) -> tuple[str, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-qm", "one")
    first = _git(path, "rev-parse", "HEAD")
    (path / "b.txt").write_text("b\n", encoding="utf-8")
    _git(path, "add", "b.txt")
    _git(path, "commit", "-qm", "two")
    return first, _git(path, "rev-parse", "HEAD")


def _deletion_only_two_commit_repo(path: Path) -> tuple[str, str]:
    """A NON-empty range whose second commit adds no line: it only deletes a file.

    This is the measured shape gitleaks reports `0 commits scanned` for — `sources/git.go:323`
    skips a deleted file before the commit reaches `commitMap` — so it is the one range that tells
    an honest emptiness test (`git rev-list --count`) apart from a fragment-count gate.
    """
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    for name in ("a.txt", "b.txt"):
        (path / name).write_text(f"{name}\n", encoding="utf-8")
    _git(path, "add", "a.txt", "b.txt")
    _git(path, "commit", "-qm", "one")
    first = _git(path, "rev-parse", "HEAD")
    _git(path, "rm", "-q", "b.txt")
    _git(path, "commit", "-qm", "two (deletes only, adds no line)")
    return first, _git(path, "rev-parse", "HEAD")


def _scan_run_body() -> str:
    """The `run:` body of the scan step, exactly as GitHub would hand it to bash."""
    steps = yaml.safe_load(SECURITY_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["secrets"]["steps"]
    matching = [step for step in steps if step.get("name") == SCAN_STEP]
    assert len(matching) == 1, f"expected exactly one {SCAN_STEP!r} step, found {len(matching)}"
    body = matching[0].get("run")
    assert isinstance(body, str) and body.strip(), f"{SCAN_STEP!r} has no run body"
    return body


def _run_scan(
    tmp_path: Path,
    *,
    event: str,
    base: str = "",
    head: str = "",
    before: str = "",
    same_range: bool = False,
    delete_only: bool = False,
    rewind: bool = False,
    stub_output: str = "2 commits scanned.\nno leaks found\n",
    stub_rc: int = 0,
) -> tuple[subprocess.CompletedProcess[str], list[str], str, str]:
    """Run the workflow's own scan step.

    Returns (process, stub-gitleaks argv lines, first commit sha, head commit sha) so a case can
    assert the exact range the step built. `same_range` collapses both endpoints onto one commit —
    the empty range a moved/rewritten base produces. `delete_only` builds a non-empty range whose
    second commit adds no line.
    """
    repo = tmp_path / "repo"
    build = _deletion_only_two_commit_repo if delete_only else _two_commit_repo
    first, second = build(repo)
    base = second if same_range else (base or first)
    head = second if same_range else (head or second)
    if rewind:
        # A REWIND force-push: `before` is a DESCENDANT of the pushed commit, so it resolves
        # perfectly (that is what keeps the unreachable-`before` arm out of the picture) while
        # `before..SHA` is legitimately 0 commits.
        before, head = second, first

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gitleaks"
    stub.write_text(_GITLEAKS_STUB, encoding="utf-8")
    stub.chmod(0o755)
    argv_log = tmp_path / "gitleaks.argv"
    # Actions always exports RUNNER_TEMP; the step writes the base's config there, so the
    # harness has to provide one or `set -u` would red for the wrong reason.
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    policy_log = tmp_path / "gitleaks.policy"

    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _scan_run_body()],
        cwd=repo,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "EVENT_NAME": event,
            "PR_BASE": base,
            "PR_HEAD": head,
            "PUSH_BEFORE": before,
            "SHA": head,
            "STUB_OUTPUT": stub_output,
            "STUB_RC": str(stub_rc),
            "STUB_ARGV": str(argv_log),
            "STUB_POLICY": str(policy_log),
            "RUNNER_TEMP": str(runner_temp),
            "ALLOWLIST_NAME": ALLOWLIST_NAME,
        },
    )
    argv = argv_log.read_text(encoding="utf-8").splitlines() if argv_log.exists() else []
    return proc, argv, first, second


#: One behaviour — "the step's verdict says nothing more than what it actually scanned" — over the
#: inputs that distinguish an honest verdict from a green scan of nothing. `expect_rc` is 0 or
#: NONZERO (the workflow's refusals are all `exit 1`; the exact code is not the contract).
_SCAN_CASES = [
    pytest.param(
        dict(event="pull_request"),
        dict(
            fails=False,
            output=("scanned 2 commit(s)",),
            gitleaks_ran=True,
            range_="change",
        ),
        id="valid-pr-range-passes",
    ),
    # THE FALSE PASS: measured on gitleaks 8.30.1, an empty range exits 0 with "0 commits
    # scanned". The refusal is asked of GIT (`rev-list --count` = 0) and happens BEFORE gitleaks
    # runs, so `gitleaks_ran` is False. Mutation pinned: neutralise the `rev-list --count` check
    # (`if [ "$commits" -lt 1 ]` → `if false`) and this case goes green.
    pytest.param(
        dict(event="pull_request", same_range=True, stub_output="0 commits scanned.\nno leaks found\n"),
        dict(fails=True, output=("is empty",), gitleaks_ran=False, range_=None),
        id="empty-range-refused",
    ),
    # ⛔ THE FALSE BLOCK (#15287 review F1): the range is NON-empty (one commit) but that commit
    # only deletes a file, so gitleaks 8.30.1 honestly reports `0 commits scanned` — verified in
    # `sources/git.go:323` and `detect/detect.go:262-263`. A gate on that count refuses the PR and
    # the author cannot fix it: there is no line to add. Mutation pinned: restore the shipped
    # `if [ "$scanned" -lt 1 ]; then` and this case exits 1.
    pytest.param(
        dict(
            event="pull_request",
            delete_only=True,
            stub_output="0 commits scanned.\nno leaks found\n",
        ),
        dict(fails=False, output=("scanned 0 commit(s)",), gitleaks_ran=True, range_="change"),
        id="delete-only-range-passes",
    ),
    # Same shape on the `-1 <sha>` tip form (first push / workflow_dispatch): a deletion-only tip
    # commit also reports `0 commits scanned`, so any `>= 1` gate on the count false-blocks there
    # too. There is no revision range to ask git about, so nothing may refuse it.
    pytest.param(
        dict(
            event="push",
            before=_ZERO_SHA,
            delete_only=True,
            stub_output="0 commits scanned.\n",
        ),
        dict(fails=False, output=("scanned 0 commit(s)",), gitleaks_ran=True, range_="tip"),
        id="tip-delete-only-passes",
    ),
    # A force-pushed-away `before`/`base.sha` is not in the clone. Mutation pinned: deleting the
    # `rev-parse --verify` loop lets gitleaks run on a range whose end does not exist.
    pytest.param(
        dict(event="pull_request", base="1" * 40, head="2" * 40, stub_output="0 commits scanned.\n"),
        dict(fails=True, output=("is not in this clone",), gitleaks_ran=False, range_=None),
        id="unresolvable-endpoint-refused",
    ),
    pytest.param(
        dict(event="pull_request", stub_output="no leaks found\n"),
        dict(fails=True, output=("did not run",), gitleaks_ran=True, range_=None),
        id="missing-commit-count-refused",
    ),
    # gitleaks' own rc is propagated: the guard must not swallow a real finding.
    pytest.param(
        dict(
            event="pull_request",
            stub_output="1 commits scanned.\nleaks found\n",
            stub_rc=1,
        ),
        dict(fails=True, output=(), gitleaks_ran=True, range_=None),
        id="reported-leak-fails",
    ),
    # The all-zero `before` falls back to the tip, spelled `-1 <sha>` so a root commit cannot
    # make the range unparseable.
    pytest.param(
        dict(event="push", before=_ZERO_SHA, stub_output="1 commits scanned.\n"),
        dict(fails=False, output=(), gitleaks_ran=True, range_="tip"),
        id="first-push-scans-tip-commit",
    ),
    # ⛔ A FORCE-PUSH TO `main` (#15287 review F3). After a force-push, `github.event.before` is
    # reachable from no ref, and `actions/checkout` with `fetch-depth: 0` fetches refs and tags
    # but NOT orphaned objects — so `before` is absent from the clone. Treating that as the
    # unresolvable-endpoint refusal would RED `main` for a legitimate force-push, with a message
    # that reads like the gate doing its job. The step asks for the object, and when it still will
    # not resolve it DEGRADES to the tip form (the pushed commit is always present).
    # Mutation pinned: remove the `push`-only degradation above the endpoint loop and this case
    # exits 1 on "is not in this clone".
    pytest.param(
        dict(event="push", before="1" * 40, stub_output="1 commits scanned.\n"),
        dict(fails=False, output=("is unreachable",), gitleaks_ran=True, range_="tip"),
        id="force-pushed-before-degrades-to-tip",
    ),
    # ⛔ A REWIND FORCE-PUSH (#15287 review, P1). The second arm of the same problem, and the
    # one the unreachable-`before` degradation does NOT cover: a force-push that resets `main`
    # back to an ancestor leaves `before` perfectly REACHABLE (the discarded commit is usually
    # held by a tag or another branch), so the degradation is skipped, `before..SHA` is
    # legitimately 0 commits, and the empty-range refusal REDDED `main` for a force-push nobody
    # can clear — a green-gate problem in the opposite direction. The refusal is therefore
    # EVENT-AWARE: degrade on `push` (the pushed commit is always in the clone), keep it on
    # `pull_request` (the base is fixed by the event, so a silent downgrade would change what
    # was asked for — `empty-range-refused` above is that other half).
    # Mutation pinned: restore the unconditional `exit 1` and this case exits 1 having scanned
    # nothing.
    pytest.param(
        dict(event="push", rewind=True, stub_output="1 commits scanned.\n"),
        dict(
            fails=False,
            output=("rewind force-push", "scanned 1 commit(s)"),
            gitleaks_ran=True,
            range_="tip-first",
        ),
        id="rewind-force-push-degrades-to-tip",
    ),
]


def _run_scan_with_config(tmp_path: Path, *, where: str, **stub_env: str) -> tuple[
    subprocess.CompletedProcess[str], str, Path, Path
]:
    """Run the scan step over a repo whose `.gitleaks.toml` sits at `where` ("base" or "head").

    Returns (process, resolved-policy text, repo path, RUNNER_TEMP path) — the policy text is what
    the stub gitleaks recorded for `GITLEAKS_CONFIG` (`NONE` = built-in defaults).
    """
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    if where == "rewind":
        # A REWIND: the scanned commit is the ANCESTOR, and `before` is the DESCENDANT that was
        # discarded — which here carries the config. So "the base's policy" would be a policy from
        # the discarded future; the correct answer is the scanned commit's OWN parent (none here).
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-qm", "one (ancestor: the commit a rewind lands on)")
        ancestor = _git(repo, "rev-parse", "HEAD")
        (repo / ALLOWLIST_NAME).write_text(ALLOWLIST, encoding="utf-8")
        _git(repo, "add", ALLOWLIST_NAME)
        _git(repo, "commit", "-qm", "two (descendant: discarded, carries the config)")
        descendant = _git(repo, "rev-parse", "HEAD")
        policy_log = tmp_path / "gitleaks.policy"
        return _scan_once(
            tmp_path, repo,
            env={
                "EVENT_NAME": "push",
                "PR_BASE": "",
                "PR_HEAD": "",
                "PUSH_BEFORE": descendant,
                "SHA": ancestor,
            },
            policy_log=policy_log,
        )
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    if where == "base":
        (repo / ALLOWLIST_NAME).write_text(BASE_CONFIG, encoding="utf-8")
        _git(repo, "add", "a.txt", ALLOWLIST_NAME)
    elif where in {"head-ignore", "base-ignore"}:
        # The repo's OWN ignore policy, landed BEFORE this change.
        (repo / IGNORE_NAME).write_text(BASE_IGNORE, encoding="utf-8")
        _git(repo, "add", "a.txt", IGNORE_NAME)
    elif where in {
        "unreachable",
        "rulesless",
        "tableblind",
        "extendpath",
        "extendabs",
        "extendcap",
        "extendcap2",
        "unparseable",
    }:
        # The parent of the pushed commit carries the policy (`before` will not resolve), or the
        # base carries a config that can detect NOTHING — three shapes of that: no `[extend]` at
        # all, `useDefault = true` under the WRONG table (a line-oriented guard accepts it), and an
        # `[extend] path` that gitleaks resolves against the CHECKOUT — plus a config that is not
        # TOML at all.
        _base_policy = {
            "unreachable": BASE_CONFIG,
            "rulesless": RULELESS_CONFIG,
            "tableblind": TABLE_BLIND_CONFIG,
            "extendpath": EXTEND_PATH_CONFIG,
            "extendabs": EXTEND_ABS_CONFIG,
            "extendcap": EXTEND_CAP_CONFIG,
            "extendcap2": EXTEND_TABLE_CAP_CONFIG,
            "unparseable": UNPARSEABLE_CONFIG,
        }[where]
        (repo / ALLOWLIST_NAME).write_text(_base_policy, encoding="utf-8")
        _git(repo, "add", "a.txt", ALLOWLIST_NAME)
    else:
        _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "one")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    # ⛔ THE REPO HAS TO LOOK LIKE A CHECKOUT OF A PROTECTED BRANCH. The step refuses a policy base
    # that is not an ancestor of the default branch, because on a push event the candidate is a
    # commit the PUSHER authored — so `origin/main` has to exist here or every case would take the
    # "no policy base" path and none of them would grade a policy at all.
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    # ⛔ THE LITERAL IS BUILT FROM TWO HALVES, and that is load-bearing: this fixture must look
    # like a secret to the STUB but must not MATCH a rule in the real `secrets (gitleaks)` job,
    # which scans this file on every PR. Nothing else works — an inline allow comment carries no
    # weight (the scan passes `--ignore-gitleaks-allow`) and an allowlist entry for our own test
    # file would be the very "policy from inside the change" this job refuses. Split, the diff
    # line never contains a contiguous key (measured: rc=0 split, rc=1 joined).
    (repo / "leak.txt").write_text(AWS_FIXTURE + "\n", encoding="utf-8")
    if where == "head-ignore":
        # ⛔ THE CHANGE SMUGGLES ITS OWN SILENCER: it adds `.gitleaksignore` naming the very
        # finding, and leaves the repo's policy untouched. A step that only moves `.gitleaks.toml`
        # aside reports a clean scan over a real key (measured on the pinned binary: rc=0,
        # `no leaks found`).
        (repo / IGNORE_NAME).write_text(BASE_IGNORE + IGNORE_ENTRY, encoding="utf-8")
        _git(repo, "add", "leak.txt", IGNORE_NAME)
    elif where == "base-ignore":
        # The repo's policy ALREADY covers this fixture, and the change does not touch it — the
        # step must honour it, or every repo that ever allowlisted something turns red.
        _git(repo, "add", "leak.txt")
    elif where == "unreachable":
        # Nothing to change: the policy lives on `SHA^` and `PUSH_BEFORE` points nowhere.
        _git(repo, "add", "leak.txt")
    elif where == "base":
        # ⛔ THE CHANGE REPLACES THE POLICY. Without this the checkout's bytes ARE the base's bytes,
        # and every assertion below would also pass for an implementation that reads the policy out
        # of the working tree — the very bypass this test exists to prevent.
        (repo / ALLOWLIST_NAME).write_text(ALLOWLIST, encoding="utf-8")
        _git(repo, "add", "leak.txt", ALLOWLIST_NAME)
    else:
        (repo / ALLOWLIST_NAME).write_text(ALLOWLIST, encoding="utf-8")
        _git(repo, "add", "leak.txt", ALLOWLIST_NAME)
    _git(repo, "commit", "-qm", "two")
    head = _git(repo, "rev-parse", "HEAD")

    if where in {"rulesless", "tableblind", "extendpath"}:
        # The base policy is measurably BLIND (or resolves its rules from the checkout): with the
        # pinned binary it reports `no leaks found` over a planted AWS key (see the config
        # constants). The stub is told that, because a stub cannot detect anything — the assertion
        # is about what the STEP does with a policy it cannot trust.
        extra_env = {"STUB_CANARY_BLIND": "1"}
    else:
        extra_env = {}

    if where == "unreachable":
        # A force-push: `before` is an object this clone does not have, so the step must fall back
        # to the pushed commit's parent — and it must clear `base_rev` to get there.
        return _scan_once(
            tmp_path, repo,
            env={
                "EVENT_NAME": "push",
                "PR_BASE": "",
                "PR_HEAD": "",
                "PUSH_BEFORE": "1" * 40,
                "SHA": head,
                **extra_env,
            },
            policy_log=tmp_path / "gitleaks.policy",
        )
    return _scan_once(
        tmp_path, repo,
        env={
            "EVENT_NAME": "pull_request",
            "PR_BASE": base,
            "PR_HEAD": head,
            "PUSH_BEFORE": "",
            "SHA": head,
            **extra_env,
            **stub_env,
        },
        policy_log=tmp_path / "gitleaks.policy",
    )


def _run_scan_with_suppression(tmp_path: Path, *, carrier: str) -> tuple[
    subprocess.CompletedProcess[str], list[str], Path
]:
    """Run the scan step over a change that carries its own SUPPRESSION (`carrier`).

    `carrier` is `"ignore-file"` (the change adds `.gitleaksignore`) or `"allow-comment"` (an
    added line carries `# gitleaks:allow`). Both were measured fail-open on gitleaks 8.30.1:
    a two-commit branch whose second commit adds `.gitleaksignore` with the first commit's
    fingerprint scans `rc=0 / no leaks found`, and `AWS_ACCESS_KEY_ID=AKIA… # gitleaks:allow`
    scans `rc=0 / no leaks found`. Returning the stub's argv lets the caller assert the flag
    that pins the ignore path, so this cannot pass by the step refusing for an unrelated reason.
    """
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "one")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    leak = AWS_FIXTURE
    # The second commit is the change: it ships the secret AND the suppression for it.
    (repo / "leak.txt").write_text(f"{leak}\n", encoding="utf-8")
    _git(repo, "add", "leak.txt")
    _git(repo, "commit", "-qm", "two (ships the secret, and its own suppression)")
    fingerprint_source = _git(repo, "rev-parse", "HEAD")
    if carrier == "ignore-file":
        (repo / IGNORE_NAME).write_text(f"{fingerprint_source}:leak.txt:aws-access-token:1\n", encoding="utf-8")
        _git(repo, "add", IGNORE_NAME)
        _git(repo, "commit", "-qm", "three (adds the ignore file)")
    else:
        (repo / "leak.txt").write_text(f"{leak}  # gitleaks:allow\n", encoding="utf-8")
        _git(repo, "add", "leak.txt")
        _git(repo, "commit", "-qm", "three (marks the secret allowed inline)")
    head = _git(repo, "rev-parse", "HEAD")
    argv_log = repo.parent / "gitleaks.argv"
    policy_log = repo.parent / "gitleaks.policy"
    bin_dir = repo.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "gitleaks"
    stub.write_text(_GITLEAKS_STUB, encoding="utf-8")
    stub.chmod(0o755)
    runner_temp = repo.parent / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _scan_run_body()],
        cwd=repo,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "STUB_OUTPUT": "3 commits scanned.\nno leaks found\n",
            "STUB_RC": "0",
            "STUB_ARGV": str(argv_log),
            "STUB_POLICY": str(policy_log),
            "RUNNER_TEMP": str(runner_temp),
            "ALLOWLIST_NAME": ALLOWLIST_NAME,
            "IGNORE_NAME": IGNORE_NAME,
            "EVENT_NAME": "pull_request",
            "PR_BASE": base,
            "PR_HEAD": head,
            "PUSH_BEFORE": "",
            "SHA": head,
        },
    )
    argv = argv_log.read_text(encoding="utf-8").splitlines() if argv_log.exists() else []
    return proc, argv, repo


def _seeded_two_commit_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """A repo with a base commit and a head commit that adds a (stubbed) secret."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "one")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    (repo / "leak.txt").write_text(AWS_FIXTURE + "\n", encoding="utf-8")
    _git(repo, "add", "leak.txt")
    _git(repo, "commit", "-qm", "two")
    return repo, base, _git(repo, "rev-parse", "HEAD")


def _scan_once(
    tmp_path: Path, repo: Path, *, env: dict[str, str], policy_log: Path
) -> tuple[subprocess.CompletedProcess[str], list[str], Path, Path]:
    """Run the scan step over `repo` with `env`, returning the policy record the stub wrote."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "gitleaks"
    stub.write_text(_GITLEAKS_STUB, encoding="utf-8")
    stub.chmod(0o755)
    if env.get("OLD_GIT"):  # "1" (diff-merges) or an ls-tree mode — see _OLD_GIT_STUB
        fake_git = bin_dir / "git"
        fake_git.write_text(_OLD_GIT_STUB, encoding="utf-8")
        fake_git.chmod(0o755)
        # ⛔ the wrapper must delegate to the REAL git, or `git` in bin_dir finds itself and
        # recurses forever (measured: a 300 s timeout, which reads like a hung lane)
        env = {**env, "REAL_GIT": shutil.which("git") or "/usr/bin/git"}
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _scan_run_body()],
        cwd=repo,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "STUB_OUTPUT": "1 commits scanned.\nno leaks found\n",
            "STUB_RC": "0",
            "STUB_ARGV": str(tmp_path / "gitleaks.argv"),
            "STUB_POLICY": str(policy_log),
            "STUB_CANARY_TREE": str(tmp_path / "canary.tree"),
            "RUNNER_TEMP": str(runner_temp),
            "ALLOWLIST_NAME": ALLOWLIST_NAME,
            "IGNORE_NAME": IGNORE_NAME,
            **env,
        },
    )
    lines = policy_log.read_text(encoding="utf-8").splitlines() if policy_log.exists() else []
    return proc, lines, repo, runner_temp


def test_the_scan_never_takes_its_policy_from_the_change_it_scans(tmp_path: Path) -> None:
    """#15287 review P1: a change must not be able to allowlist the secret it introduces.

    gitleaks 8.30.1 AUTO-LOADS `${source}/.gitleaks.toml` when no config is given
    (`cmd/git.go:43` -> `initConfig(source)`, `cmd/root.go:189`), and `source` is this job's
    checkout — the PR's own tree. Measured on the pinned binary: the SAME commit adding
    `AWS_ACCESS_KEY_ID=AKIA…` is rc=1 without a config and rc=0 with a working-tree
    `.gitleaks.toml` whose allowlist covers the file, and the "using existing gitleaks config"
    line is `Debug()`, so the job log shows nothing either. That is a green gate that looked at
    nothing, reached by editing a file the gate itself reads.

    Both directions are graded, because a fix that only MOVES the config aside would regress the
    other world: when the base already carries a policy, THAT policy must be applied, so a
    repository allowlist keeps working instead of silently falling back to defaults.
    """
    def _policy(lines: list[str]) -> str:
        return lines[0] if lines else ""

    def _checkout_state(lines: list[str]) -> str:
        for line in lines:
            if line.startswith("checkout_config="):
                return line.split("=", 1)[1]
        return "<not recorded>"

    # 1. THE ATTACK: the config arrives with the change, and the base has none.
    proc, lines, repo, runner_temp = _run_scan_with_config(tmp_path / "attack", where="head")
    policy = _policy(lines)
    assert proc.returncode == 0, f"the planted range should scan cleanly, got {proc.returncode}:\n{proc.stdout}"
    assert _checkout_state(lines) == "absent", (
        "the change's `.gitleaks.toml` was LOADABLE while gitleaks ran (the stub sampled `$PWD` at "
        "scan time) — that is the bypass itself: gitleaks auto-loads it as the policy")
    assert policy == "NONE", (
        "the scan ran with a policy from somewhere it should not: GITLEAKS_CONFIG="
        f"{policy!r}. The config applied must be the BASE's (there is none here) or gitleaks' "
        "built-in defaults — never the copy the change itself added")
    assert "no .gitleaks.toml at the base" in proc.stdout, (
        f"the step did not say which policy it used:\n{proc.stdout}")
    assert not (repo / ALLOWLIST_NAME).exists(), (
        "the checkout's `.gitleaks.toml` was still in place when gitleaks ran, so it could be "
        "AUTO-LOADED as the policy — move it aside for the duration of the run")
    assert (runner_temp / "checked-out.gitleaks.toml").exists(), (
        "the checkout's config was neither applied nor preserved — the step should move it to "
        "$RUNNER_TEMP rather than leaving it loadable")

    # 2. THE POLICY THAT ALREADY EXISTS — and the CHANGE REPLACES IT, so the base's bytes and the
    #    checkout's bytes differ. That is what makes this case able to tell "read the base blob"
    #    from "read whatever is in the working tree".
    proc, lines, repo, runner_temp = _run_scan_with_config(tmp_path / "base-config", where="base")
    policy = _policy(lines)
    assert proc.returncode == 0, proc.stdout
    assert _checkout_state(lines) == "absent", (
        "the change's replacement `.gitleaks.toml` was loadable at scan time")
    assert policy != "NONE", (
        "the base carries a `.gitleaks.toml` and the scan ignored it — that silently discards the "
        "repository's allowlist and is the false-block half of this fix")
    assert Path(policy).read_text(encoding="utf-8") == BASE_CONFIG, (
        f"the applied policy is not the BASE's: {policy} does not hold the base's config — an "
        "implementation that reads the working tree would pass a weaker assertion here, because "
        "the change REPLACED that file with its own allowlist")
    assert not (repo / ALLOWLIST_NAME).exists(), (
        "the checked-out copy was left in place even though the base's copy was applied")

    # 3. THE REWIND ARM: `before` is a DESCENDANT of the scanned commit, so its config POSTDATES
    #    the tree being scanned. Applying it would be a policy from the discarded future — and the
    #    step used to keep `base_rev` here while clearing it in the sibling unreachable-`before`
    #    arm, so this case is what holds the two arms in line.
    proc, lines, repo, runner_temp = _run_scan_with_config(tmp_path / "rewind", where="rewind")
    policy = _policy(lines)
    assert proc.returncode == 0, proc.stdout
    assert "rewind force-push" in proc.stdout, (
        f"the rewind arm did not degrade as expected:\n{proc.stdout}")
    assert policy == "NONE", (
        "the rewind arm applied the DISCARDED descendant's `.gitleaks.toml` as the policy "
        f"(GITLEAKS_CONFIG={policy!r}) — a policy that postdates the scanned commit. Clear "
        "`base_rev` in that degrade, as the unreachable-`before` arm already does")


def test_neither_the_ignore_file_nor_the_diff_can_be_read_from_the_change(
    tmp_path: Path,
) -> None:
    """The policy has THREE channels, and closing one does not close the others.

    `.gitleaks.toml` was the first (closed in the previous round). The other two are silent:
    `.gitleaksignore` drops a finding by fingerprint, and a `.gitattributes` `binary`/`-diff`
    marker makes `git log -p` emit no hunk at all, so the file is never read. Both are reachable
    by the change being scanned, and both were measured GREEN on the pinned binary before this
    test existed — a real AWS key, `no leaks found`, rc=0. The stub cannot detect a secret, so
    these assertions are on the recorded STATE the step left behind (which is the mechanism that
    made it green, and the only thing pytest can observe hermetically); the real-binary rendering
    is in the PR's measurement table.
    """
    # 1. A change that ships its own `.gitleaksignore` naming its own leak cannot silence it.
    _proc, policy, _repo, runner_temp = _run_scan_with_config(tmp_path / "smuggle", where="head-ignore")
    assert "checkout_ignore=absent" in policy, (
        "the checkout's `.gitleaksignore` was still in place while gitleaks ran, so the change "
        "that added it could suppress the finding that should fail it"
    )
    assert (runner_temp / "checked-out.gitleaksignore").exists(), (
        "the checkout's ignore file was not moved aside"
    )
    inherited = runner_temp / ".gitleaksignore"
    assert inherited.read_text(encoding="utf-8") == BASE_IGNORE, (
        "the ignore file consulted during the scan is not the BASE's: a smuggled entry reached it"
    )
    # The ignore DIRECTORY is named explicitly, because `-i` alone does not stop gitleaks reading
    # `<source>/.gitleaksignore` (`cmd/root.go:317`).
    assert "--gitleaks-ignore-path" in (tmp_path / "smuggle" / "gitleaks.argv").read_text(
        encoding="utf-8"
    )

    # 2. The repo's own pre-existing policy is still honoured — the fix must not turn every
    #    repo that ever allowlisted a fixture red.
    _proc, policy, _repo, runner_temp = _run_scan_with_config(tmp_path / "honour", where="base-ignore")
    assert "checkout_ignore=absent" in policy
    assert BASE_IGNORE in (runner_temp / ".gitleaksignore").read_text(encoding="utf-8"), (
        "the base's `.gitleaksignore` was not carried over, so a repo's landed policy is ignored"
    )

    # 3. `.gitattributes` cannot hide the diff: `--text` is what forces git to emit hunks for a
    #    file the change marked binary. Without it the leak is never read and the scan is green.
    argv = (tmp_path / "honour" / "gitleaks.argv").read_text(encoding="utf-8")
    assert "--text" in argv, (
        "gitleaks shells `git log -p` without `--text`, so a `.gitattributes` `binary` marker in "
        "the change suppresses its own hunks"
    )

    # 4. The unreachable-`before` arm must ALSO clear `base_rev`. Without it the `${SHA}^` fallback
    #    is never reached and the repo policy silently degrades to gitleaks' defaults (the rewind
    #    arm's sibling line is pinned by the policy test; this one is pinned here).
    _proc, policy, _repo, runner_temp = _run_scan_with_config(tmp_path / "gone", where="unreachable")
    assert policy[0] != "NONE", (
        "with `before` unresolvable the scan fell back to gitleaks' built-in defaults instead of "
        "the pushed commit's parent policy"
    )
    assert (runner_temp / "gitleaks.toml").read_text(encoding="utf-8") == BASE_CONFIG


def test_a_base_policy_that_cannot_fire_is_refused(tmp_path: Path) -> None:
    """A policy the base applies verbatim can be EMPTY, and an empty policy is a permanent green.

    A supplied config REPLACES gitleaks' embedded rule set unless it extends the defaults or
    defines its own rules — and at this log level gitleaks says nothing, so the run reports
    `no leaks found`, exit 0, over a real key. The PR that lands such a config is scanned with
    defaults (its own copy is moved aside), so it lands green and every later PR is blind. The
    scan therefore refuses a base policy that cannot fire. Measured on the pinned binary: with
    `title = "repo"` as the whole policy, a commit adding a real AWS key scans clean.
    """
    proc, _policy, _repo, _rt = _run_scan_with_config(tmp_path / "blind", where="rulesless")
    assert proc.returncode != 0, (
        "a base config that defines no rules was applied verbatim, leaving the scan with zero "
        "rules — it reports 'no leaks found' over anything, forever"
    )
    assert "cannot detect a secret at" in proc.stdout, (
        f"the refusal did not say the policy could not fire:\n{proc.stdout}"
    )
    # ⛔ `gitleaks.argv` IS NOT UNDER `runner-temp`. `_scan_once` writes it to
    # `<case>/gitleaks.argv`, so the three `assert not (runner_temp / "gitleaks.argv")` checks this
    # test used to make were asserted against a path that is NEVER created — a guard that passes on
    # nothing, and would have kept passing with the scan running.
    assert not (tmp_path / "blind" / "gitleaks.argv").exists(), (
        "gitleaks still ran with a policy that cannot detect anything"
    )

    # The TWO shapes a line-oriented guard lets through, so the check must be TOML-aware:
    # `useDefault = true` under a table that is not `[extend]` defines no rules and extends
    # nothing, and `[extend] path` names a file gitleaks resolves against the CHECKOUT — the
    # change under review would supply the policy. Both measured blind/hijacked on the pinned
    # binary, both accepted by a `grep` for the token.
    # `useDefault = true` under a table that is not `[extend]` defines no rules and extends
    # nothing — a pure SHAPE question, so it is caught by ASKING THE POLICY TO FIRE.
    proc, _policy, _repo, _rt = _run_scan_with_config(
        tmp_path / "tableblind", where="tableblind"
    )
    assert proc.returncode != 0, "a 'tableblind' base policy was ACCEPTED"
    assert "cannot detect a secret at" in proc.stdout, proc.stdout
    assert not (tmp_path / "tableblind" / "gitleaks.argv").exists(), (
        "gitleaks ran with a blind policy"
    )

    # ⛔ `[extend] path` IS NOT A SHAPE QUESTION, AND THE PROBE CANNOT ANSWER IT. The probe asks
    # "can this policy fire", never "where did its rules come from" — so a probe-only guard is
    # blind to the ABSOLUTE spelling (it and the real scan load the same change-supplied file and
    # both fire, while the loaded rules allowlist the real secret). Refused mechanically, which is
    # the only thing that covers the absolute form.
    for where in ("extendpath", "extendabs", "extendcap", "extendcap2"):
        proc, _policy, _repo, _rt = _run_scan_with_config(
            tmp_path / where, where=where
        )
        assert proc.returncode != 0, (
            f"a '{where}' base policy was ACCEPTED — a change that ships the extend target "
            "controls the rule set of the scan that grades it"
        )
        assert "'[extend] path'" in proc.stdout, (
            f"the refusal did not name the extend path:\n{proc.stdout}"
        )
        assert not (tmp_path / where / "gitleaks.argv").exists(), (
            f"gitleaks ran with a '{where}' policy that cannot be trusted"
        )

    # ⛔ A CONFIG THE SCANNER CANNOT LOAD IS REFUSED AS THAT, not reported as blindness at every
    # path: gitleaks exits 1 with no finding for an unparseable policy, and the two causes are
    # indistinguishable to anything that reads only the exit code.
    proc, _policy, _repo, _rt = _run_scan_with_config(
        tmp_path / "unparseable", where="unparseable"
    )
    assert proc.returncode != 0, "an unparseable base policy was ACCEPTED"
    assert "not parseable TOML" in proc.stdout, proc.stdout

    # ⛔ THE PROBE MUST SIT AT THE PATHS THE SCAN READS. Planted beside them, a policy allowlisting
    # `paths = ['^tortoise/']` leaves the real scan blind while the probe still fires — measured:
    # `no leaks found`, rc=0 over a real key under `tortoise/`. So the probe tree mirrors the
    # change's own paths and is scanned from inside itself, so no probe-dir name appears in the
    # reported path (otherwise a rule scoped to `path = '<probe-name>'` is satisfied by the probe
    # and only by the probe).
    _proc, _policy, repo, _rt = _run_scan_with_config(tmp_path / "probe", where="base")
    tree = (tmp_path / "probe" / "canary.tree").read_text(encoding="utf-8").splitlines()
    probe_cwd = tree[0].removeprefix("cwd=")
    probe_files = [line.removeprefix("./") for line in tree[1:]]
    assert probe_cwd != str(repo), (
        "the probe ran in the checkout, so an [extend] path in the base policy could resolve to a "
        "file this change shipped"
    )
    # The probe is a file inside each DIRECTORY the change touches (not the changed files
    # themselves, which may be binary — gitleaks skips those, and a probe that is skipped reads
    # as a blind policy). The fixture's only changed file is `leak.txt` at the repo root, so the
    # probe must be a TOP-LEVEL file: under a probe-specific directory a path-scoped allowlist
    # covering the change would leave the real scan blind while the probe still fired.
    assert probe_files == [p for p in probe_files if "/" not in p], (
        "the probe is not at the change's own directory — a path-scoped allowlist covering that "
        f"directory would blind the real scan while the probe fires. probed: {probe_files!r}"
    )
    probe_names = [f for f in probe_files if "policy-probe-" in f]
    assert probe_names, probe_files
    # ⛔ THE PROBE MUST CARRY THE CHANGE'S OWN EXTENSION AND BOTH SECRET KINDS. A fixed-shape
    # probe (always `.txt`, always an AWS key) grades neither: measured, a policy allowlisting
    # `.py` paths reported `no leaks found` over a real key in a `.py` file while the `.txt` probe
    # fired, and a policy whose only rule knew the AWS shape passed while a GitHub token in the
    # change went unseen.
    # the change touches `.txt` and `.toml` (the fixture's head also edits the policy file), so the
    # probe must carry exactly those extensions — a hardcoded `.txt` probe would miss a policy that
    # allowlists the extension the change actually touches.
    assert {name.rsplit("-", 1)[-1].split(".", 1)[-1] for name in probe_names} == {
        "txt",
        "toml",
    }, probe_names
    assert {name.rsplit("-", 1)[-1].split(".")[0] for name in probe_names} == {
        "aws",
        "pat",
    }, f"the probe does not carry both secret kinds: {probe_names!r}"

    # And ANY suppressed probe is a refusal: the policy cannot see a place this change touches.
    for stub_env, why in (
        ({"STUB_CANARY_ALLOWED_EXTS": ".txt"}, "an extension allowlist covers the probe"),
        ({"STUB_CANARY_BLIND_KINDS": "pat"}, "the policy cannot see a GitHub token"),
    ):
        proc2, _policy2, _repo2, _rt2 = _run_scan_with_config(
            tmp_path / why.split()[1], where="base", **stub_env
        )
        assert proc2.returncode != 0, f"accepted a policy where {why}"
        assert "cannot detect a secret at" in proc2.stdout, proc2.stdout

    # ⛔ A PATH STARTING WITH `-` MUST NOT BE READ AS AN OPTION. `dirname -dash/x.py` aborts the
    # step under `set -e` with no `::error::` at all — a false block whose text blames the tool, in
    # a security workflow. Spaces, `$( )`, `*` and `?` are safe because every expansion is quoted;
    # only the leading dash needs `--`.
    dash = tmp_path / "dash"
    (dash / "-dash").mkdir(parents=True)
    _git(dash, "init", "-q", "-b", "main")
    (dash / "a.txt").write_text("a\n", encoding="utf-8")
    # a base policy, so the PROBE actually runs — it is the probe's `dirname` that the leading
    # dash would break, and without a config the probe is skipped entirely
    (dash / ALLOWLIST_NAME).write_text(BASE_CONFIG, encoding="utf-8")
    _git(dash, "add", "a.txt", ALLOWLIST_NAME)
    _git(dash, "commit", "-qm", "one")
    first = _git(dash, "rev-parse", "HEAD")
    (dash / "-dash" / "leak.txt").write_text(AWS_FIXTURE + "\n", encoding="utf-8")
    _git(dash, "add", "--", "-dash/leak.txt")
    _git(dash, "commit", "-qm", "two")
    second = _git(dash, "rev-parse", "HEAD")
    proc3, _argv3, _repo3, _rt3 = _scan_once(
        dash,
        dash,
        env={
            "EVENT_NAME": "pull_request",
            "PR_BASE": first,
            "PR_HEAD": second,
            "PUSH_BEFORE": "",
            "SHA": second,
            "STUB_RC": "1",
            "STUB_OUTPUT": "1 commits scanned.\nleaks found: 1\n",
        },
        policy_log=dash / "gitleaks.policy",
    )
    assert "invalid option" not in proc3.stdout + proc3.stderr, (
        f"a path starting with `-` was parsed as an option:\n{proc3.stdout}{proc3.stderr}"
    )
    assert proc3.returncode == 1, f"the scan did not run normally: {proc3.returncode}\n{proc3.stdout}"

    # The half that makes `rc=1` mean "fired": a config-load FTL also exits 1, and accepting it
    # reopens the `[extend] path` takeover (the probe cannot resolve the path, exits 1, and the
    # real scan then takes the change's rule set).
    _proc, _policy, _repo, _rt = _run_scan_with_config(
        tmp_path / "ftl", where="base", STUB_CANARY_FTL="1"
    )
    assert _proc.returncode != 0, (
        "a canary run that FAILED TO LOAD the policy (rc=1, no finding) was accepted as 'the "
        "policy fires'"
    )


def test_a_git_too_old_for_the_merge_flag_refuses_instead_of_reporting_green(
    tmp_path: Path,
) -> None:
    """gitleaks fails OPEN when its own `git log` fails: no patches, `0 commits scanned`, exit 0.

    `--diff-merges=first-parent` needs git >= 2.31, and `runs-on` is a label served by images this
    repo does not pin. Measured with a git that rejects the flag: `unknown option 'diff-merges'`,
    `0 commits scanned`, `no leaks found`, rc=0 — over a range containing a real AWS key. The
    liveness check cannot catch it on its own (a count line IS printed), so the step preflights the
    flag. ⛔ THE OTHER FAIL-OPEN — a git new enough for the flag that still fails INSIDE gitleaks —
    is a different mechanism with its own test
    (`test_a_git_failure_inside_gitleaks_is_not_reported_as_a_clean_scan`); this test asserted
    nothing about it while claiming to, which is why a mutant dropping that refusal survived.
    """
    repo, base, head = _seeded_two_commit_repo(tmp_path / "oldgit")
    proc, argv, _repo, _rt = _scan_once(
        tmp_path / "oldgit",
        repo,
        env={
            "EVENT_NAME": "pull_request",
            "PR_BASE": base,
            "PR_HEAD": head,
            "PUSH_BEFORE": "",
            "SHA": head,
            "OLD_GIT": "1",
        },
        policy_log=tmp_path / "oldgit" / "gitleaks.policy",
    )
    assert proc.returncode != 0, (
        "a git that cannot honour --diff-merges reported a GREEN scan — it read nothing, and "
        "gitleaks calls that `no leaks found`"
    )
    assert "does not support --diff-merges" in proc.stdout, (
        f"the refusal did not name the git version:\n{proc.stdout}"
    )
    assert not argv, f"the range scan ran on a git that cannot honour its flags. argv: {argv!r}"


def test_a_git_failure_inside_gitleaks_is_not_reported_as_a_clean_scan(tmp_path: Path) -> None:
    """The SECOND git-fails-open path: gitleaks' own subprocess fails and it exits 0 anyway.

    gitleaks prints `ERR error="stderr is not empty"`, still prints `0 commits scanned` and
    `no leaks found`, and exits 0. The count line is PRESENT, so the liveness check cannot
    distinguish this from an honest empty range — the marker is the only channel that says the
    scan did not happen. Measured mutant: `if grep -q 'stderr is not empty'` -> `if false` left
    the whole suite green before this case existed (review F2), which is the class this PR exists
    to remove: a guard in the workflow that nothing in the tree asserts.
    """
    repo, base, head = _seeded_two_commit_repo(tmp_path / "stderrfail")
    proc, _argv, _repo, _rt = _scan_once(
        tmp_path / "stderrfail",
        repo,
        env={
            "EVENT_NAME": "pull_request",
            "PR_BASE": base,
            "PR_HEAD": head,
            "PUSH_BEFORE": "",
            "SHA": head,
            "STUB_STDERR_FAIL": "1",
        },
        policy_log=tmp_path / "stderrfail" / "gitleaks.policy",
    )
    assert proc.returncode != 0, (
        "gitleaks reported a failed `git log` ('stderr is not empty') and the step passed it off "
        f"as a clean scan:\n{proc.stdout}"
    )
    assert "nothing was scanned" in proc.stdout, (
        f"the refusal did not say the range was never read:\n{proc.stdout}"
    )


def test_the_probe_covers_every_path_the_scan_reads(tmp_path: Path) -> None:
    """The canary probe is only worth what its PATH SET is worth — and it is graded on paths.

    Three ways the set was not the scan's set, each measured:

    * a `| head -50` prefix graded **4 of the 10** (directory, extension) shapes THIS PR touches
      (`git log` lists newest-first, so every earlier shape fell off the end), and because
      `pipefail` is set, once the `git log` stream outgrew the ~64 KB pipe buffer git died of
      SIGPIPE and the bare assignment killed the step with **rc=141 and no output at all**;
    * listing without `--no-renames` hides a rename's SOURCE directory. No other guard in the repo
      covers this command — `tests/test_ci_selection.py`'s predicate matches `git` + `diff` +
      `--name-only` only (measured: 0 commands matched, and deleting the flag left the suite green);
    * a plain `git log --name-only` emits **no paths for a merge commit** (measured on this
      branch's own `95f5780f`: 0 lines plain, 67 with `--diff-merges=first-parent`), so content
      introduced while resolving a conflict was READ by the scan and never probed.

    One behaviour, three inputs: the probe must reach every directory the SCAN reads. Drop any one
    of the three properties and exactly one case below reds.
    """

    def probed_dirs(root: Path, repo: Path, base: str, head: str) -> tuple[int, set[str]]:
        proc, _lines, _repo, _rt = _scan_once(
            root,
            repo,
            env={
                "EVENT_NAME": "pull_request",
                "PR_BASE": base,
                "PR_HEAD": head,
                "PUSH_BEFORE": "",
                "SHA": head,
            },
            policy_log=root / "gitleaks.policy",
        )
        tree = (root / "canary.tree").read_text(encoding="utf-8").splitlines()
        return proc.returncode, {Path(line).parent.as_posix() for line in tree[1:]}

    def seed(root: Path, *files: str) -> tuple[Path, str]:
        repo = root / "repo"
        repo.mkdir(parents=True)
        _git(repo, "init", "-q", "-b", "main")
        (repo / ALLOWLIST_NAME).write_text(BASE_CONFIG, encoding="utf-8")
        for name in files:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text("base\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base: the repository's policy")
        base_sha = _git(repo, "rev-parse", "HEAD")
        # the step only trusts a policy base that is history on the default branch
        _git(repo, "update-ref", "refs/remotes/origin/main", base_sha)
        return repo, base_sha

    # (a) A RENAME: the SOURCE directory must be probed, or a base allowlist covering it blinds
    #     the real scan exactly where the change lives. ⛔ THE SOURCE FILE IS IN THE BASE, so the
    #     rename is the range's ONLY change — if the range also created it, the source path would
    #     be listed from the creating commit and the case would pass with the flag deleted.
    root = tmp_path / "rename"
    root.mkdir()
    repo, base = seed(root, "olddir/key.py")
    (repo / "newdir").mkdir()
    _git(repo, "mv", "olddir/key.py", "newdir/key.py")
    _git(repo, "commit", "-qm", "rename olddir -> newdir")
    rc, dirs = probed_dirs(root, repo, base, _git(repo, "rev-parse", "HEAD"))
    assert rc == 0, f"the scan refused a plain rename (rc={rc})"
    assert {"olddir", "newdir"} <= dirs, (
        "the probe skipped a directory a RENAME touches — without `--no-renames` only the "
        f"destination is listed, so a policy allowlisting the source is never graded. probed: {sorted(dirs)}"
    )

    # (b) A LONG PATH LIST: a directory whose only mention is past any fixed prefix.
    root = tmp_path / "long"
    root.mkdir()
    repo, base = seed(root)
    (repo / "deep").mkdir()
    (repo / "deep" / "key.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "deep/key.py")
    _git(repo, "commit", "-qm", "oldest: touches deep/")
    for index in range(60):
        (repo / f"f{index}.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "60 files at the root")
    (repo / "leak.txt").write_text(AWS_FIXTURE + "\n", encoding="utf-8")
    _git(repo, "add", "leak.txt")
    _git(repo, "commit", "-qm", "head")
    rc, dirs = probed_dirs(root, repo, base, _git(repo, "rev-parse", "HEAD"))
    assert rc == 0, f"the scan refused a long but ordinary range (rc={rc})"
    assert "deep" in dirs, (
        "the probe skipped a directory the change touches because the path list was TRUNCATED "
        f"— a policy allowlisting it would pass the probe and blind the scan. probed: {sorted(dirs)}"
    )

    # (c) A MERGE COMMIT: the file exists only in the conflict resolution, so only the
    #     `--diff-merges=first-parent` form of the listing can see it — the same flag the scan uses.
    root = tmp_path / "merge"
    root.mkdir()
    repo, base = seed(root, "shared.txt")
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "shared.txt").write_text("side\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "side edit")
    _git(repo, "checkout", "-q", "main")
    (repo / "shared.txt").write_text("main\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "main edit")
    # A REAL conflict, so the merge commit is the only place `mergeonly/` exists. rc=1 is expected.
    subprocess.run(
        ["git", "merge", "--no-ff", "-m", "merge side", "side"],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **_GIT_ENV},
    )
    (repo / "shared.txt").write_text("merged\n", encoding="utf-8")
    (repo / "mergeonly").mkdir()
    (repo / "mergeonly" / "key.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "merge side (conflict resolved)")
    rc, dirs = probed_dirs(root, repo, base, _git(repo, "rev-parse", "HEAD"))
    assert rc == 0, f"the scan refused a merge range (rc={rc})"
    assert "mergeonly" in dirs, (
        "the probe skipped a directory introduced by a MERGE COMMIT's conflict resolution — "
        "plain `git log --name-only` emits no paths for a merge, so the scan reads it and the "
        f"probe does not. probed: {sorted(dirs)}"
    )


@pytest.mark.parametrize(("case", "expect"), _SCAN_CASES)
def test_the_scan_step_reports_only_what_it_actually_scanned(
    tmp_path: Path, case: dict, expect: dict
) -> None:
    """The step's exit code, message and scanned range are graded for every input that
    distinguishes an honest verdict from a green scan that looked at nothing."""
    proc, argv, first, second = _run_scan(tmp_path, **case)
    combined = f"{proc.stdout}\n{proc.stderr}"

    assert (proc.returncode == 0) is not expect["fails"], combined
    for fragment in expect["output"]:
        assert fragment in combined, f"expected {fragment!r} in:\n{combined}"
    assert bool(argv) is expect["gitleaks_ran"], f"gitleaks invocation mismatch: {argv}"
    if expect["gitleaks_ran"]:
        assert len(argv) == 1, argv
        assert " git " in f" {argv[0]} ", argv[0]
    if expect["range_"] == "change":
        # The CHANGE range, not a full history.
        assert f"--log-opts=--text --diff-merges=first-parent {first}..{second}" in argv[0], argv[0]
    elif expect["range_"] == "tip":
        assert f"--log-opts=--text --diff-merges=first-parent -1 {second}" in argv[0], argv[0]
    elif expect["range_"] == "tip-first":
        # The REWIND form: the pushed commit is the ANCESTOR, so the tip scan must name it.
        assert f"--log-opts=--text --diff-merges=first-parent -1 {first}" in argv[0], argv[0]


# ── the `S` band: every selected id exists, is live, and fires ────────────────────────────

#: A planted violation per selected id: the rule's OWN documented bad example (or the minimal
#: call shape its checker keys on), self-contained so no dependency must be installed — ruff
#: matches these on the AST, not on an import it resolves.
_RULE_PROBES: dict[str, str] = {
    # RCE / unsafe deserialisation.
    "S301": "import pickle\n\npickle.loads(b'')\n",
    "S302": "import marshal\n\nmarshal.loads(b'')\n",
    # Archive extraction and shell execution.
    "S202": "import tarfile\n\ntarfile.open('a.tar').extractall()\n",
    # S602 is THE `subprocess(..., shell=True)` check; S604 is a different rule that fires only
    # on a NON-subprocess call carrying `shell=True` (hence the fake module below). An earlier
    # revision of the band selected S604 while claiming to gate shell injection and did not.
    "S602": "import subprocess\n\nsubprocess.run('ls', shell=True)\n",
    "S604": "import my_custom_subprocess\n\nmy_custom_subprocess.run('ls', shell=True)\n",
    "S605": "import os\n\nos.system('ls')\n",
    "S606": "import os\n\nos.spawnlp(os.P_NOWAIT, '/bin/mycmd', 'mycmd', 'x')\n",
    "S609": "import subprocess\n\nsubprocess.run('chmod 777 /tmp/*', shell=True)\n",
    "S601": "import paramiko\n\nparamiko.exec_command('ls')\n",
    # TLS and transport: "we turned verification off".
    "S113": "import requests\n\nrequests.get('http://example.com')\n",
    "S323": "import ssl\n\nssl._create_unverified_context()\n",
    "S501": "import requests\n\nrequests.get('http://example.com', verify=False)\n",
    "S502": "import ssl\n\nssl.wrap_socket(ssl.SSLSocket(), ssl_version=ssl.PROTOCOL_SSLv3)\n",
    "S504": "import ssl\n\nssl.wrap_socket(ssl.SSLSocket())\n",
    "S505": (
        "from cryptography.hazmat.primitives.asymmetric import rsa\n\n"
        "rsa.generate_private_key(public_exponent=65537, key_size=1024)\n"
    ),
    "S507": (
        "from paramiko import client\n\n"
        "ssh_client = client.SSHClient()\n"
        "ssh_client.set_missing_host_key_policy(client.AutoAddPolicy)\n"
    ),
    # Cryptography: algorithm choices that are wrong by construction.
    "S303": "from Crypto.Hash import MD5\n\nMD5.new()\n",
    "S304": "from Crypto.Cipher import DES\n\nDES.new(b'12345678')\n",
    "S305": (
        "from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes\n\n"
        "Cipher(algorithms.ARC4(b'key'), modes.ECB(b'iv'))\n"
    ),
    # Web rendering (the hosted dashboard and the docs surfaces). These ids resolve the
    # BINDING the file writes, not an installed package: the probe must CARRY the
    # `from flask import Flask` / `from mako.template import Template` import line, because the
    # bare call alone does not fire (measured — `app.run(debug=True)` with no import passes).
    # The package itself need not be installed, which is the fact a reader wrongly infers from
    # `uv.lock` when the band excludes an id "because the library is not locked".
    "S201": "from flask import Flask\n\napp = Flask(__name__)\napp.run(debug=True)\n",
    "S702": 'from mako.template import Template\n\nTemplate("<div>${x}</div>").render(x="a")\n',
    "S308": (
        "from django.utils.safestring import mark_safe\n\n"
        "def render(username):\n"
        "    return mark_safe(f'<i>{username}</i>')\n"
    ),
    "S701": "import jinja2\n\njinja2.Environment(autoescape=False)\n",
    "S704": (
        "from markupsafe import Markup\n\n"
        "content = '<script>alert(1)</script>'\n"
        "html = Markup(f'<b>{content}</b>')\n"
    ),
}


def _selected_security_ids() -> list[str]:
    with PYPROJECT.open("rb") as fh:
        select = tomllib.load(fh)["tool"]["ruff"]["lint"]["select"]
    return [rule for rule in select if rule.startswith("S") and rule[1:].isdigit()]


def test_every_selected_security_id_is_a_live_guard(tmp_path: Path) -> None:
    """The band's whole claim is "each id is a regression guard, not a backlog": every selected
    id must be probed, exist in the installed ruff, not be preview-gated/removed, and fire on its
    planted violation.

    The probe map and the config are compared BOTH ways: an id added to `select` without a probe
    is red (unguarded), and a probe left behind by a removed id is red too (rot). All three
    failure modes are aggregated into one assertion so the message names every offending id.

    ⛔ The two-way set comparison runs EVERYWHERE; the exists/preview/fires half needs a resolvable
    ruff and SKIPS without one, so `ruff` is declared in the `test` extra as well as the `dev`
    group — otherwise this half is green in exactly the legs that execute the suite, and an id
    that silently became a no-op (the `#10423` shape) would pass CI. `_ruff_binary()` prefers the
    tree's own `.venv`, so a dev box and a CI install grade the same rule set.
    """
    selected = _selected_security_ids()
    assert selected, "no `S` ids selected — the security band was removed wholesale"
    assert set(_RULE_PROBES) == set(selected), (
        f"probe map and pyproject `select` disagree: "
        f"unprobed={sorted(set(selected) - set(_RULE_PROBES))} "
        f"stale-probes={sorted(set(_RULE_PROBES) - set(selected))}"
    )

    ruff = _ruff_binary()
    failures: list[str] = []
    for rule in sorted(_RULE_PROBES):
        meta = subprocess.run(
            [ruff, "rule", rule, "--output-format", "json"], capture_output=True, text=True
        )
        if meta.returncode != 0:
            failures.append(f"{rule}: ruff does not know this rule — {meta.stderr.strip()}")
            continue
        info = json.loads(meta.stdout)
        status = info.get("status") or {}
        if info.get("preview") or "Preview" in status or "Removed" in status:
            failures.append(f"{rule}: cannot fire — status={status!r} preview={info.get('preview')!r}")

        probe = tmp_path / f"{rule.lower()}_probe.py"
        probe.write_text(_RULE_PROBES[rule], encoding="utf-8")
        check = subprocess.run(
            [
                ruff, "check", "--isolated", "--no-cache", "--output-format", "json",
                "--select", rule, str(probe),
            ],
            capture_output=True,
            text=True,
        )
        fired = [f for f in json.loads(check.stdout or "[]") if f.get("code") == rule]
        if not fired:
            failures.append(f"{rule}: planted violation not detected (rc={check.returncode})")
        if "has no effect" in check.stderr:
            failures.append(f"{rule}: selection has no effect — {check.stderr.strip()}")
    assert not failures, "the `S` band is not a live guard:\n" + "\n".join(failures)


# ── the run-level concurrency group: a push must not be able to drop the audit ──────────

#: The `github.*` contexts a run-level `concurrency.group` may use, resolved for the events that
#: share `refs/heads/main`. Deliberately narrow: an expression using a context that is not here
#: fails the test rather than being graded as a literal no run will ever see.
#: Two distinct commits, so a caller can prove two pushes do NOT share a group.
_PUSH_SHA = "a" * 40
_OTHER_PUSH_SHA = "b" * 40

_CONCURRENCY_CONTEXTS: dict[str, dict[str, str]] = {
    "push": {
        "github.workflow": "security",
        "github.ref": "refs/heads/main",
        "github.event_name": "push",
        "github.sha": _PUSH_SHA,
    },
    "schedule": {
        "github.workflow": "security",
        "github.ref": "refs/heads/main",
        "github.event_name": "schedule",
        "github.sha": _PUSH_SHA,
    },
    "pull_request": {
        "github.workflow": "security",
        "github.ref": "refs/pull/15287/merge",
        "github.event_name": "pull_request",
        "github.sha": _PUSH_SHA,
    },
}

#: The one non-trivial expression shape `concurrency.group` uses here: `cond == 'x' && 'y' || ctx`.
#: Evaluated STRUCTURALLY and never by `eval`, so an expression this test cannot read is a FAILURE
#: rather than a silent pass over a literal that no run will ever see.
_TERNARY_RE = re.compile(
    r"^(?P<cond>github\.[\w.]+)\s*==\s*'(?P<want>[^']*)'\s*&&\s*'(?P<yes>[^']*)'\s*\|\|\s*(?P<no>github\.[\w.]+)$"
)
_BLOCK_RE = re.compile(r"\$\{\{\s*(?P<body>[^}]+?)\s*\}\}")


def _eval_block(body: str, ctx: dict[str, str]) -> str:
    """Resolve ONE `${{ ... }}` body against a single event's context."""
    body = body.strip()
    ternary = _TERNARY_RE.match(body)
    if ternary:
        cond, no = ternary.group("cond"), ternary.group("no")
        assert cond in ctx and no in ctx, (
            f"concurrency ternary {body!r} names a context _CONCURRENCY_CONTEXTS does not "
            f"resolve for this event ({sorted(ctx)}) - extend it deliberately"
        )
        return ternary.group("yes") if ctx[cond] == ternary.group("want") else ctx[no]
    assert body in ctx, (
        f"concurrency expression {body!r} is not a context this test resolves ({sorted(ctx)}) - "
        "extend _CONCURRENCY_CONTEXTS deliberately instead of grading a literal no run will ever see"
    )
    return ctx[body]


def _resolve_concurrency(expr: str, event_name: str, *, sha: str | None = None) -> str:
    """Substitute the `github.*` contexts a concurrency expression may carry for one event.

    `sha` overrides the event's default commit, which is how a caller proves that two DIFFERENT
    pushes do not share a group.
    """
    ctx = dict(_CONCURRENCY_CONTEXTS[event_name])
    if sha is not None:
        ctx["github.sha"] = sha
    resolved = _BLOCK_RE.sub(lambda m: _eval_block(m.group("body"), ctx), expr)
    assert "${{" not in resolved, (
        f"concurrency expression {expr!r} still carries an unresolved context after "
        f"substituting {sorted(ctx)} - extend _CONCURRENCY_CONTEXTS deliberately instead of "
        "grading a literal that no run will ever see"
    )
    return resolved


def test_the_scheduled_audit_is_not_dropped_by_a_push_run() -> None:
    """#15287 review F2, pinned as behaviour: a queued `schedule` run and a queued `push` run must
    land in DIFFERENT concurrency groups.

    `github.ref` is `refs/heads/main` for BOTH events, and `cancel-in-progress` is false for both
    (only `pull_request` cancels). So a group keyed on the ref alone puts them in one group, and
    GitHub keeps at most ONE pending run per group — the previously pending one is cancelled and
    replaced. A push arriving while a run was in progress therefore replaced the queued weekly CVE
    audit, which then did not run for another week, with no red to say it had been dropped.
    """
    doc = yaml.safe_load(SECURITY_WORKFLOW.read_text(encoding="utf-8"))
    conc = doc.get("concurrency")
    assert isinstance(conc, dict), f"security.yml: `concurrency:` must be a mapping, got {conc!r}"
    group = str(conc.get("group", "")).strip()
    assert group, "security.yml: `concurrency.group` is empty"

    schedule_group = _resolve_concurrency(group, "schedule")
    push_group = _resolve_concurrency(group, "push")
    assert schedule_group != push_group, (
        f"the weekly `schedule` audit and a `push` to main resolve to the SAME concurrency group "
        f"{schedule_group!r}. GitHub keeps one pending run per group and cancels the older pending "
        "one, and neither event cancels in progress — so a queued push silently replaces the "
        "queued audit and it does not run for another week. Key the group on the event too "
        "(e.g. `${{ github.event_name }}`)."
    )

    # ⛔ AND TWO PUSHES TO MAIN MUST NOT SHARE A GROUP EITHER (#15287 review follow-up).
    #   Keying on `event_name` fixed schedule-vs-push, but every push to main still resolved to one
    #   group (`push` + `refs/heads/main`), so a push arriving while an earlier push run was still
    #   PENDING replaced it — and a push run scans only its own `before..sha`, so the replaced run's
    #   commits were then scanned by nothing, with no red to say so. Asserting only
    #   `schedule != push` stays green over that shape, which is the vacuity this row removes.
    push_a = _resolve_concurrency(group, "push", sha=_PUSH_SHA)
    push_b = _resolve_concurrency(group, "push", sha=_OTHER_PUSH_SHA)
    assert push_a != push_b, (
        f"two pushes to main at DIFFERENT commits resolve to the SAME concurrency group {push_a!r}. "
        "GitHub cancels the previously pending run when a new run queues in a group, and a push run "
        "scans only `before..sha` - so the replaced run's commits are never scanned and nothing reds. "
        "Discriminate non-PR runs per commit (e.g. `${{ github.sha }}`)."
    )

    # ⛔ THE PULL_REQUEST ARM MUST STAY STABLE ACROSS PUSHES, or `cancel-in-progress` is dead: a
    #   per-commit key on PRs would give every push its own group, so a superseded PR run would
    #   never be cancelled. This is the other half of the same expression - pinning only the non-PR
    #   uniqueness would let a fix that keys EVERYTHING on the sha regress it silently.
    pr_a = _resolve_concurrency(group, "pull_request", sha=_PUSH_SHA)
    pr_b = _resolve_concurrency(group, "pull_request", sha=_OTHER_PUSH_SHA)
    assert pr_a == pr_b, (
        f"two pushes to the same PR resolve to DIFFERENT concurrency groups ({pr_a!r} vs {pr_b!r}), "
        "so `cancel-in-progress: true` can never supersede an older PR run - the sha must "
        "discriminate non-PR runs only."
    )


#: The jobs whose whole point is to BLOCK. Their wiring is what makes them gates, so it is graded
#: as behaviour rather than trusted from the file's shape.
_GATING_JOBS = ("secrets", "dependencies")

#: ONE `github.event_name` comparison and nothing else — see `_resolve_event_if` for why a looser
#: shape is a false-PASS waiting to happen.
_SIMPLE_EVENT_IF = re.compile(r"'([^']*)'\s*(==|!=)\s*'([^']*)'")


def _resolve_event_if(expr: str, event_name: str) -> bool:
    """Resolve a job- or step-level `if:` that compares `github.event_name`, for ONE event.

    ⛔ IT ACCEPTS ONLY A SINGLE COMPARISON, and that is the point (#15287 review cycle 2, P1).
    The first cut split on the operator and tested each side for surrounding quotes, which
    HALF-PARSES a compound expression: measured on
    `github.event_name != 'pull_request' || github.event_name == 'push'` the right operand became
    `'pull_request' || 'push'`, it passed the quote test, and the comparison
    `pull_request` vs `pull_request' || 'push` returned NOT-equal — i.e. `True`, on an expression
    that is `False` for a `pull_request`. A gate that never runs on a PR was graded REACHABLE by
    the very arm written to catch that. So the match is a `fullmatch` and anything else with
    `&&`, `||`, `${{ }}` or extra tokens RAISES rather than being believed.
    """
    text = str(expr).strip()
    if text == "" or text.lower() == "true":
        return True
    if text.lower() == "false":
        return False
    substituted = text.replace("github.event_name", repr(event_name))
    match = _SIMPLE_EVENT_IF.fullmatch(substituted)
    if match is None:
        raise AssertionError(
            f"`if: {expr}` is not a shape this resolver understands. It accepts ONLY one "
            "`github.event_name == '<x>'` / `!= '<x>'` comparison (or a bare true/false); a "
            "compound expression needs a real evaluator, and guessing here is how a dead gate "
            "gets graded reachable. Extend this deliberately if the workflow gains one."
        )
    left, op, right = match.groups()
    equal = left == right
    return equal if op == "==" else not equal


def _disarming_dependency_review_inputs(inputs: dict) -> list[str]:
    """The `with:` inputs that turn `dependency-review-action` into a dashboard.

    Each predicate is the documented meaning of the input at v5.0.1, not a spelling guess:
      * `warn-only` — "this action will always complete with success";
      * `vulnerability-check: false` — "determine if vulnerability checks should be performed";
      * `allow-ghsas` — allowlists named advisories, so the finding is suppressed;
      * `fail-on-severity` — the step sets `high`; `critical` blocks strictly less and `low`/
        `moderate` more, so anything other than `high` is a different contract than the one the
        job documents. Values are compared lower-cased because YAML/action inputs are strings.
    """

    def _falsey(value: object) -> bool:
        return str(value).strip().strip("'\"").lower() in {"false", "0", "no", "off"}

    disarming: list[str] = []
    for key, value in inputs.items():
        normalised = str(value).strip().strip("'\"")
        if key == "warn-only":
            off = not _falsey(value)
        elif key == "vulnerability-check":
            off = _falsey(value)
        elif key == "allow-ghsas":
            off = normalised not in {"", "[]", "null", "~"}
        elif key == "fail-on-severity":
            off = normalised.lower() != "high"
        else:
            off = False
        if off:
            disarming.append(f"{key}: {value}")
    return disarming


def test_each_gating_job_is_reachable_on_a_pull_request_and_cannot_fail_open() -> None:
    r"""#15287 review F3: the SUITE pinned the step bodies and nothing pinned the WIRING.

    Measured on the reviewed head: flipping `jobs.secrets.if` to
    `github.event_name == 'schedule'` — a gate that then runs on NO pull request at all — left
    `11 passed`. So did adding `continue-on-error: true` to the `Scan the change range` step, and
    so would passing the vendored action's `warn-only` input. Each of those permanently disarms
    the baseline while every test stays green, which is the fail-open shape this file exists to
    prevent: a gate that cannot fail is worse than no gate, because it reports success.

    Three claims, each about the wiring rather than the body:
      1. each gating job is REACHABLE on `pull_request` (its `if:` resolves true there), because
         the baseline's whole value is on the PR path;
      2. no gating job or step carries `continue-on-error`, which turns any red into a green;
      3. the dependency-review step passes NO input that disarms the vendored action — not only
         `warn-only`, but `vulnerability-check: false`, `allow-ghsas` and a `fail-on-severity`
         weaker than the `high` this job documents (see `_disarming_dependency_review_inputs`).
    """
    doc = yaml.safe_load(SECURITY_WORKFLOW.read_text(encoding="utf-8"))
    jobs = doc.get("jobs") or {}

    # ⛔ THE TRIGGER IS PART OF THE WIRING (#15287 review cycle 2, P2). Resolving every `if:`
    # against `pull_request` proves nothing if the workflow never fires on that event, or fires
    # only for a subset of paths: measured, deleting `pull_request:` from `on:` and adding
    # `paths: ['tortoise/**']` each left this file GREEN while the baseline ran on no PR. PyYAML
    # parses a bare `on:` key as boolean `True` (YAML 1.1), so both spellings are read.
    triggers = doc.get(True) if True in doc else doc.get("on")
    assert triggers is not None, "security.yml declares no `on:` trigger block at all"
    if isinstance(triggers, str):
        triggers = {triggers: None}
    assert isinstance(triggers, dict) and "pull_request" in triggers, (
        f"security.yml's `on:` is {triggers!r} — it does not trigger on `pull_request`, so no "
        "gating job can run on a PR however its `if:` reads"
    )
    pr_trigger = triggers["pull_request"]
    if isinstance(pr_trigger, dict):
        for key in ("paths", "paths-ignore", "branches", "branches-ignore"):
            assert key not in pr_trigger, (
                f"security.yml's `on.pull_request` filters on `{key}` ({pr_trigger[key]!r}) — the "
                "baseline would silently skip every PR outside that subset, which is a gate that "
                "reports nothing rather than a gate that passed"
            )
        # ⛔ `types:` IS THE FOURTH WAY TO MAKE THE GATE UNREACHABLE (#15287 review cycle 3, P2):
        # measured, `on.pull_request.types: [closed]` left this arm GREEN while both gating jobs
        # ran on no OPEN pull request — the baseline would grade the PR after it had already been
        # merged. Absent means the default set (`opened`/`synchronize`/`reopened`); present must
        # still cover the two events a code change arrives through.
        if "types" in pr_trigger:
            declared = pr_trigger["types"]
            declared = [declared] if isinstance(declared, str) else list(declared or [])
            missing = {"opened", "synchronize"} - set(declared)
            assert not missing, (
                f"security.yml's `on.pull_request.types` is {declared!r}, which omits "
                f"{sorted(missing)} — a PR that is opened or pushed to would not run the "
                "baseline at all, so the gate would only ever see a PR it was pointed at"
            )

    for job_id in _GATING_JOBS:
        assert job_id in jobs, (
            f"security.yml no longer defines the `{job_id}` job — re-anchor this pin rather than "
            "deleting it, or the baseline's blocking half is gone with nothing red"
        )
        job = jobs[job_id] or {}
        condition = job.get("if")
        assert condition is None or _resolve_event_if(condition, "pull_request"), (
            f"`jobs.{job_id}.if` is {condition!r}, which is FALSE for a `pull_request` event — "
            "the gate then runs on no pull request at all. The baseline is enforced on the PR "
            "path; a job that cannot be reached there is decoration."
        )
        # ⛔ `needs:` IS THE FIFTH WAY (#15287 review cycle 3, P2): measured, giving `secrets`
        # `needs: [dependency-audit]` left this arm GREEN while the gate was skipped on every PR,
        # because `dependency-audit` itself is schedule-only. A gating job is only as reachable as
        # the jobs it waits on, so every dependency's own `if:` is resolved here too — transitively,
        # through the same resolver, so a chain cannot hide a schedule-only ancestor.
        pending = list(job.get("needs") or [])
        seen: set[str] = set()
        while pending:
            dep = pending.pop()
            if dep in seen or dep in _GATING_JOBS:
                continue
            seen.add(dep)
            assert dep in jobs, (
                f"`jobs.{job_id}.needs` names `{dep}`, which this workflow does not define — the "
                "job can never become runnable"
            )
            dep_job = jobs[dep] or {}
            dep_condition = dep_job.get("if")
            assert dep_condition is None or _resolve_event_if(dep_condition, "pull_request"), (
                f"`jobs.{job_id}` needs `{dep}`, whose `if: {dep_condition}` is FALSE on a "
                "`pull_request` — so the gate is SKIPPED on every PR while its own `if:` reads "
                "as reachable"
            )
            pending.extend(dep_job.get("needs") or [])
        assert not job.get("continue-on-error"), (
            f"`jobs.{job_id}` sets `continue-on-error` — that converts every red this gate "
            "produces into a green run, which is the fail-open shape it exists to prevent"
        )
        for step in job.get("steps") or []:
            name = step.get("name") or step.get("uses") or "<unnamed step>"
            # ⛔ A STEP-LEVEL `if:` DISARMS THE GATE JUST AS EFFECTIVELY as a job-level one
            # (#15287 review cycle 2, P2): measured, `if: false` and
            # `if: github.event_name == 'schedule'` on the scan step each left this file green.
            if step.get("if") is not None:
                assert _resolve_event_if(step["if"], "pull_request"), (
                    f"`jobs.{job_id}` step {name!r} has `if: {step['if']}` — FALSE on a "
                    "`pull_request`, so the step never runs on the PR path"
                )
            assert not step.get("continue-on-error"), (
                f"`jobs.{job_id}` step {name!r} sets `continue-on-error` — a failing gate step "
                "would report success"
            )
            # ⛔ EVERY DISARM SWITCH, NOT JUST `warn-only` (review at 96f0b6ef, P2 — measured).
            # The arm refused one input while three others disarm the same action just as
            # completely, and the docstring above claimed the vendored action's disarm switch
            # (singular), i.e. completeness. At the pinned `actions/dependency-review-action@v5.0.1`
            # `action.yml` declares `vulnerability-check: "A boolean to determine if vulnerability
            # checks should be performed"`, `allow-ghsas: "Comma-separated list of allowed GitHub
            # Advisory IDs"` and `fail-on-severity` (`low|moderate|high|critical`, i.e. anything
            # below `high` blocks less than this job claims). Measured: a copy of this workflow with
            # `vulnerability-check: false` on that step left THIS ARM green, and the whole security
            # suite green — a fully disarmed gate certified by the file built to prove it cannot be
            # disarmed.
            disarming = _disarming_dependency_review_inputs(step.get("with") or {})
            if disarming:
                raise AssertionError(
                    f"`jobs.{job_id}` step {name!r} passes dependency-review input(s) "
                    f"{disarming}, which disarm the gate (findings reported, step still "
                    "succeeds). The baseline's blocking half would be decoration."
                )


# ── the install step: the runner's own architecture picks the asset ────────────────────

#: The gitleaks install step, located by name for the same reason as `SCAN_STEP`.
INSTALL_STEP = "Install gitleaks"

#: Records what the install step actually ASKED FOR, which is the behaviour under test: the asset
#: URL it downloaded and the digest it verified against. Asserting the mapping through these two
#: observations is what distinguishes "the asset follows the runner" from "the text mentions
#: `uname -m`" — the shipped `Exec format error` bug satisfied the latter.
_CURL_STUB = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$@" >> "$STUB_CURL_ARGV"
out=""
prev=""
for a in "$@"; do
  if [ "$prev" = "-o" ]; then out="$a"; fi
  prev="$a"
done
[ -n "$out" ] && : > "$out"
exit 0
"""
#: ⛔ ENFORCING, not recording. A stub that always exits 0 makes the step's integrity check
#: unfalsifiable: `sha256sum -c - || true`, or a check line that loses the tarball path, would both
#: stay green (measured — that is why this is not a `cat`-and-exit-0 stub). This one verifies like
#: the real thing: the digest must equal `STUB_EXPECT_SHA` and the named file must exist.
_SHA256SUM_STUB = """#!/usr/bin/env bash
set -euo pipefail
line="$(cat)"
printf '%s\\n' "$line" >> "$STUB_SHA_STDIN"
sha="${line%% *}"
path="${line#*  }"
[ "$sha" = "${STUB_EXPECT_SHA:-}" ] || { echo "sha256sum: digest mismatch" >&2; exit 1; }
[ -f "$path" ] || { echo "$path: FAILED open or read" >&2; exit 1; }
exit 0
"""
#: `tar -xzf <tb> -C <dir> gitleaks` is where the binary appears; emit a runnable stub there so the
#: step's final `"$RUNNER_TEMP/gitleaks" version` succeeds without a real release download.
_TAR_STUB = """#!/usr/bin/env bash
set -euo pipefail
dir=""
prev=""
for a in "$@"; do
  if [ "$prev" = "-C" ]; then dir="$a"; fi
  prev="$a"
done
printf '#!/usr/bin/env bash\necho 8.30.1\n' > "$dir/gitleaks"
exit 0
"""


def _install_run_body() -> str:
    """The `run:` body of the install step, exactly as GitHub would hand it to bash."""
    doc = yaml.safe_load(SECURITY_WORKFLOW.read_text(encoding="utf-8"))
    steps = doc["jobs"]["secrets"]["steps"]
    matching = [s for s in steps if s.get("name") == INSTALL_STEP]
    assert len(matching) == 1, f"expected exactly one {INSTALL_STEP!r} step, found {len(matching)}"
    step = matching[0]
    body = step.get("run")
    assert isinstance(body, str) and body.strip(), f"{INSTALL_STEP!r} has no run body"
    return body


def _run_install(
    tmp_path: Path,
    arch: str,
    *,
    expect_sha: str = "",
    env_override: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str], str]:
    """Execute the install step's own body with `uname -m` stubbed to `arch`.

    Returns (process, curl argv, the `sha256sum` stdin line) so a case can assert WHICH asset was
    fetched and WHICH digest was verified — the two facts that decide whether the job works on the
    runner it landed on.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uname").write_text(f'#!/usr/bin/env bash\n[ "$1" = "-m" ] && echo {arch} && exit 0\necho {arch}\n', encoding="utf-8")
    (bin_dir / "curl").write_text(_CURL_STUB, encoding="utf-8")
    (bin_dir / "sha256sum").write_text(_SHA256SUM_STUB, encoding="utf-8")
    (bin_dir / "tar").write_text(_TAR_STUB, encoding="utf-8")
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    curl_argv = tmp_path / "curl.argv"
    sha_stdin = tmp_path / "sha.stdin"
    github_path = tmp_path / "github_path"

    step = next(s for s in yaml.safe_load(
        SECURITY_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["secrets"]["steps"]
        if s.get("name") == INSTALL_STEP)
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _install_run_body()],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            **{k: str(v) for k, v in (step.get("env") or {}).items()},
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_PATH": str(github_path),
            "STUB_CURL_ARGV": str(curl_argv),
            "STUB_SHA_STDIN": str(sha_stdin),
            "STUB_EXPECT_SHA": expect_sha,
            **(env_override or {}),
        },
    )
    argv = curl_argv.read_text(encoding="utf-8").splitlines() if curl_argv.exists() else []
    sha = sha_stdin.read_text(encoding="utf-8").strip() if sha_stdin.exists() else ""
    return proc, argv, sha


#: The published sha256 for gitleaks 8.30.1's Linux assets, taken from the release's own
#: `gitleaks_8.30.1_checksums.txt` and confirmed by downloading each tarball and running
#: `sha256sum -c` (2026-12-05). ⛔ PINNED HERE, never read back from the workflow: a test that
#: takes its expectation from the same env var it grades cannot see the two constants SWAPPED —
#: measured, that mutant passed every other assertion in this test.
_PUBLISHED_DIGESTS = {
    "GITLEAKS_SHA256_X64": "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
    "GITLEAKS_SHA256_ARM64": "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080",
}

#: One behaviour — "the asset and its digest follow the runner's own architecture" — over the
#: machine types this repo actually lands on. `arch` is the asset suffix and `digest_var` the env
#: var whose value must appear on `sha256sum`'s stdin. `amd64`/`arm64` are the alternate spellings
#: `uname -m` emits on some images.
_INSTALL_CASES = [
    pytest.param("x86_64", "x64", "GITLEAKS_SHA256_X64", id="x86_64-gets-the-x64-asset"),
    pytest.param("amd64", "x64", "GITLEAKS_SHA256_X64", id="amd64-gets-the-x64-asset"),
    pytest.param("aarch64", "arm64", "GITLEAKS_SHA256_ARM64", id="aarch64-gets-the-arm64-asset"),
    pytest.param("arm64", "arm64", "GITLEAKS_SHA256_ARM64", id="arm64-gets-the-arm64-asset"),
]


@pytest.mark.parametrize(("machine", "asset_arch", "digest_var"), _INSTALL_CASES)
def test_the_install_step_follows_the_runners_architecture(
    tmp_path: Path, machine: str, asset_arch: str, digest_var: str
) -> None:
    """The step's own body is EXECUTED, and what it asks `curl` and `sha256sum` for is graded.

    This is the behaviour that failed in the field: a hard-coded `linux_x64` asset on an ARM64
    runner (which registers this repo's ambiguous `runs-on` label) dies with `Exec format error`,
    a red the author cannot fix. A checksum cannot catch it — the digest is
    architecture-independent — so the only guard is that the asset AND the digest both follow
    `uname -m`.

    ⛔ A text-presence assertion is NOT enough, and this test used to make exactly that mistake:
    `arch=x64` assigned before a `case` whose arms never set it — the shipped bug — satisfies
    "the body mentions `uname -m`" and "the body mentions `${arch}`". Mutations pinned by running
    the step (each reds the case for the non-x64 machine):
      * assign `arch=x64` before the `case`                     → arm64 cases fetch the x64 asset
      * swap the two digest variables                            → the wrong digest is verified
      * drop the `aarch64|arm64` arm                             → the step refuses (case removed)
    """
    expected = _PUBLISHED_DIGESTS[digest_var]
    proc, argv, sha_stdin = _run_install(tmp_path, machine, expect_sha=expected)
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 0, combined

    url = next((a for a in argv if a.startswith("https://")), "")
    assert url.endswith(f"_linux_{asset_arch}.tar.gz"), (
        f"on a {machine} runner the step fetched {url!r}, which is not the "
        f"`linux_{asset_arch}` asset — that is the `Exec format error` bug. curl argv: {argv}"
    )
    assert "linux_x64" not in url or asset_arch == "x64", (
        f"on a {machine} runner the step fetched the x64 asset: {url!r}"
    )

    # ⛔ The expectation comes from the PUBLISHED digest, not from the workflow's own env var.
    expected_digest = _PUBLISHED_DIGESTS[digest_var]
    step_env = next(s for s in yaml.safe_load(
        SECURITY_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["secrets"]["steps"]
        if s.get("name") == INSTALL_STEP).get("env") or {}
    assert step_env.get(digest_var) == expected_digest, (
        f"{digest_var} in the workflow is {step_env.get(digest_var)!r}, which is not the published "
        f"digest {expected_digest!r} for gitleaks 8.30.1 — a swapped or stale constant would "
        "verify the wrong architecture's binary (or fail the checksum on both)"
    )
    assert expected_digest in sha_stdin, (
        f"on a {machine} runner the step verified against {sha_stdin!r}, not the digest pinned in "
        f"{digest_var} ({expected_digest!r}) — the wrong architecture's binary would be accepted"
    )


def test_the_install_step_fails_when_the_checksum_does_not_match(tmp_path: Path) -> None:
    """A failed verification must FAIL THE STEP — the check cannot be swallowed.

    ⛔ THIS IS THE HALF A RECORDING STUB CANNOT SEE. Grading which digest is *passed* says nothing
    about whether the step acts on a mismatch: with a `cat`-and-exit-0 stub, `sha256sum -c - || true`
    stayed green, i.e. the gate could be disarmed with the whole suite passing (measured). Here the
    step is run with an env digest that does NOT match the published one, so a real `sha256sum`
    fails; the assertion is on the STEP's exit code, which is what a `|| true` would hide.
    """
    published = _PUBLISHED_DIGESTS["GITLEAKS_SHA256_ARM64"]
    wrong = "0" * 64
    proc, _argv, sha_stdin = _run_install(
        tmp_path,
        "aarch64",
        expect_sha=published,
        env_override={"GITLEAKS_SHA256_ARM64": wrong},
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode != 0, (
        "the install step exited 0 after verifying a digest that does not match the tarball — the "
        "checksum result is being discarded, so an unverified binary would be installed as this "
        f"gate.\n{combined}"
    )
    assert wrong in sha_stdin, (
        f"the step did not verify the digest it was given ({wrong!r}); sha256sum stdin: {sha_stdin!r}"
    )


def test_the_install_step_refuses_an_architecture_it_has_no_asset_for(tmp_path: Path) -> None:
    """An unknown machine type must FAIL CLOSED, never install something unverified."""
    proc, argv, sha_stdin = _run_install(tmp_path, "riscv64")
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode != 0, f"an unsupported architecture exited 0:\n{combined}"
    assert "unsupported runner architecture" in combined, combined
    assert not argv, f"it still downloaded an asset on an architecture it has no digest for: {argv}"
    assert not sha_stdin, f"it still verified a digest on an unknown architecture: {sha_stdin!r}"


def test_the_scan_never_takes_its_suppressions_from_the_change_it_scans(tmp_path: Path) -> None:
    """#15287 review P0/P1: `.gitleaks.toml` is only ONE of three policy carriers.

    `gitleaks git` also reads `.gitleaksignore` (fingerprints to skip) and honours an inline
    `# gitleaks:allow` comment, and `--gitleaks-ignore-path` DEFAULTS TO `.` — this checkout. So
    the `.toml` half closes one door of three, and both remaining ones were measured fail-open on
    the pinned binary: a change adding `.gitleaksignore` with the previous commit's fingerprint
    scanned `rc=0 / no leaks found`, and a leak line marked `# gitleaks:allow` did the same.

    Two properties are graded, and they are different properties:
      * the IGNORE FILE must be neutralised for the run — moved out of the checkout, with the
        ignore path pointed somewhere the change cannot write, so the file cannot be honoured;
      * the INLINE FORM must carry NO WEIGHT. It is neutralised by `--ignore-gitleaks-allow`, not
        by a textual rule over the added diff lines: such a rule cannot tell a suppression from
        prose that names one, so it reds every change that documents the mechanism (SECURITY.md's
        own advice, and this file) — a false block in place of a bypass. The flag closes the
        bypass and has no such failure mode.
    """
    # 1. THE IGNORE-FILE ATTACK.
    proc, argv, repo = _run_scan_with_suppression(tmp_path / "ignore", carrier="ignore-file")
    assert proc.returncode == 0, f"the planted range should scan cleanly, got {proc.returncode}:\n{proc.stdout}"
    flags = " ".join(argv)
    assert "--gitleaks-ignore-path" in flags, (
        "the scan ran without `--gitleaks-ignore-path`, so gitleaks defaulted it to `.` — this "
        f"checkout — and the change's own `.gitleaksignore` was honoured. argv: {argv!r}")
    assert not (repo / IGNORE_NAME).exists(), (
        "the checkout's `.gitleaksignore` was still in place when gitleaks ran, so it could be "
        "read as the policy — move it aside for the duration of the run")
    assert "--ignore-gitleaks-allow" in flags, (
        "the scan honours inline `gitleaks:allow` comments unless `--ignore-gitleaks-allow` is "
        f"passed, so a change can ship a secret marked allowed. argv: {argv!r}")

    # 2. THE INLINE-COMMENT ATTACK: the marker is inert, so the leak is still reported. The probe
    #    is the FLAG on the real invocation — a change that also edits the step's flags is a
    #    different attack, and the range-scoped scan already refuses to run without the count.
    proc, argv, _ = _run_scan_with_suppression(tmp_path / "allow", carrier="allow-comment")
    flags = " ".join(argv)
    assert "--ignore-gitleaks-allow" in flags, (
        "the inline `gitleaks:allow` marker carries weight unless the flag is passed, so a change "
        f"can ship a secret marked allowed. argv: {argv!r}")


# ── the probe grades every path the scan reads, and only blames the policy ─────────────

def _repo_with_added_files(
    tmp_path: Path,
    name: str,
    added: list[str],
    *,
    base_policy: str | None = None,
    base_ignore: str | None = None,
) -> tuple[Path, str, str]:
    """A repo with a base commit and a HEAD commit that adds `added` (each holding a key)."""
    case = tmp_path / name
    repo = case / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    staged = ["a.txt"]
    if base_policy is not None:
        (repo / ALLOWLIST_NAME).write_text(base_policy, encoding="utf-8")
        staged.append(ALLOWLIST_NAME)
    if base_ignore is not None:
        (repo / IGNORE_NAME).write_text(base_ignore, encoding="utf-8")
        staged.append(IGNORE_NAME)
    _git(repo, "add", *staged)
    _git(repo, "commit", "-qm", "one")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    for rel in added:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(AWS_FIXTURE + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "two")
    return repo, base, _git(repo, "rev-parse", "HEAD")


def _pr_scan(
    tmp_path: Path, repo: Path, base: str, head: str, **stub_env: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the scan step for a PR; returns (process, the case dir holding its observations)."""
    case = tmp_path / f"scan-{abs(hash((base, head, tuple(sorted(stub_env)))))}"
    case.mkdir(parents=True, exist_ok=True)
    proc, _lines, _repo, _runner_temp = _scan_once(
        case,
        repo,
        env={
            "EVENT_NAME": "pull_request",
            "PR_BASE": base,
            "PR_HEAD": head,
            "PUSH_BEFORE": "",
            "SHA": head,
            **stub_env,
        },
        policy_log=case / "gitleaks.policy",
    )
    return proc, case


def test_the_probe_grades_every_path_the_scan_reads(tmp_path: Path) -> None:
    """#15287 review at 96f0b6ef: four ways the probe stopped grading what the scan reads.

    Each case is a bypass or a false block MEASURED on the base this test replaces, and each
    reds if its fix is removed:

    1. an ATTACKER-CONTROLLED CAP. The enumeration was capped at 50 paths before the unique-shape
       reduction, and `git log --name-only` emits in tree order, so the 51st path could be the
       one that matters. A base policy allowlisting `zzz/` passed a probe that never looked at
       `zzz/secret.py` while the real scan reported `no leaks found` over a real key there.
    2. a FILE-SCOPED allowlist. A synthetic sibling probe in the change's directory can never
       match `paths = ['''^tortoise/config_fixture\\.py$''']`, so the file became a blind spot
       while the refusal text claimed path allowlists were caught.
    3. an IMAGE/PDF change FALSE-BLOCKED. `[extend] useDefault = true` merges gitleaks' own global
       path allowlist (images, documents, binaries), so a probe carrying the change's extension
       was allowlisted by the DEFAULTS and the step refused a screenshot refresh — the same false
       block it had already removed once.
    """
    # 1. NOTHING BEYOND THE 50TH PATH IS DROPPED. The allowlisted directory sorts last, so a cap
    #    of 50 cuts it off — which is exactly what the old `awk 'NF && n < 50'` did.
    many = [f"aaa/f{i:02d}.txt" for i in range(1, 51)] + ["zzz/secret.py"]
    repo, base, head = _repo_with_added_files(tmp_path, "many", many, base_policy=BASE_CONFIG)
    proc, case = _pr_scan(tmp_path / "many", repo, base, head, STUB_CANARY_ALLOWLISTED="zzz")
    tree = (case / "canary.tree").read_text(encoding="utf-8")
    assert "zzz/" in tree, (
        "the probe never saw `zzz/secret.py`, the 51st path of the change — the enumeration is "
        f"capped again, so a policy allowlisting it cannot be graded. probed: {tree!r}"
    )
    assert proc.returncode != 0, (
        "a base policy allowlisting the directory the change's LAST path lands in was accepted; "
        f"the probe did not look there:\n{proc.stdout}"
    )

    # 2. A FILE-SCOPED allowlist is graded by an EXACT-PATH probe. `leak.txt` is allowlisted by
    #    PATH, not by directory or extension, so only a probe AT that path can see the blindness.
    repo, base, head = _repo_with_added_files(
        tmp_path, "file-scope", ["leak.txt"], base_policy=BASE_CONFIG
    )
    proc, case = _pr_scan(
        tmp_path / "file-scope", repo, base, head, STUB_CANARY_ALLOWED_FILES="leak.txt"
    )
    assert "leak.txt" in (case / "canary.tree").read_text(encoding="utf-8"), (
        "the probe has no canary AT the changed path, so a file-scoped allowlist can blind the "
        "scan there with nothing red"
    )
    assert proc.returncode != 0, (
        "a base policy allowlisting the changed file BY PATH was accepted — the scan then reads "
        f"nothing in the one file this change touched:\n{proc.stdout}"
    )

    # 3. A DEFAULTED extension is REPORTED, not refused. gitleaks' own defaults allowlist `.png`,
    #    so no policy can see a secret in one; charging that to the base policy refused every
    #    screenshot PR once #15291 makes this job required.
    repo, base, head = _repo_with_added_files(
        tmp_path, "png", ["docs/screenshot.png"], base_policy=BASE_CONFIG
    )
    proc, case = _pr_scan(tmp_path / "png", repo, base, head, STUB_DEFAULTS_EXTS=".png")
    assert proc.returncode == 0, (
        "a change touching only an image was REFUSED because gitleaks' own default allowlist "
        f"covers `.png` — a false block, not a policy verdict:\n{proc.stdout}"
    )
    assert "NOT graded" in proc.stdout, (
        f"the ungraded shapes were passed silently instead of reported:\n{proc.stdout}"
    )


def test_a_base_ignore_entry_cannot_silence_a_path_this_change_touches(tmp_path: Path) -> None:
    """#15287 review at 96f0b6ef, P1: a `.gitleaksignore` entry is NOT commit-scoped.

    gitleaks builds `file:rule:line` as the "global fingerprint" and skips a finding whenever it
    is in the ignore set, whatever commit produced it (`detect/detect.go:712,721`). So an entry
    PRE-LANDED on the base silences a secret a LATER change introduces at that same
    file:rule:line — measured on the pinned binary as rc=0 `no leaks found` over a real AWS key.
    The entry must therefore be honoured only for a path the range does not touch: it describes
    the file as it stood at the base, which is the rule the policy halves already apply.
    """
    # 1. THE ATTACK: an entry naming a path THIS change adds.
    repo, base, head = _repo_with_added_files(
        tmp_path,
        "smuggled-ignore",
        ["evil/key.py"],
        base_policy=BASE_CONFIG,
        base_ignore="evil/key.py:aws-access-token:1\n",
    )
    _proc, case = _pr_scan(tmp_path / "smuggled-ignore", repo, base, head)
    inherited = (case / "runner-temp" / ".gitleaksignore").read_text(encoding="utf-8")
    assert "evil/key.py" not in inherited, (
        "the base's `.gitleaksignore` entry for a path THIS change introduces was honoured, so "
        "the scan would report `no leaks found` over the key that change adds"
    )
    assert (case / "runner-temp" / ".gitleaksignore.dropped").read_text(encoding="utf-8").strip(), (
        "the dropped entry was not recorded, so the run cannot say why a landed suppression "
        "stopped applying"
    )

    # 2. THE LEGITIMATE CASE STILL WORKS: an entry for a path this change does NOT touch is a
    #    standing suppression for a known fixture and must keep suppressing, or every repo that
    #    ever allowlisted something turns red forever.
    repo, base, head = _repo_with_added_files(
        tmp_path,
        "kept-ignore",
        ["leak.txt"],
        base_policy=BASE_CONFIG,
        base_ignore="fixtures/known-key.txt:aws-access-token:1\n",
    )
    _proc, case = _pr_scan(tmp_path / "kept-ignore", repo, base, head)
    assert "fixtures/known-key.txt" in (case / "runner-temp" / ".gitleaksignore").read_text(
        encoding="utf-8"
    ), (
        "a landed suppression for a file this change does not touch was dropped, so a known "
        "fixture would red every PR"
    )


def test_a_policy_narrowed_by_mechanism_is_refused(tmp_path: Path) -> None:
    """The probe proves TWO secret kinds fire; it cannot prove the rest of the rule set survived.

    Measured on the pinned binary: a base policy of `[extend] useDefault = true` plus
    `disabledRules` for everything but the two canary ids fires BOTH canaries at every probed path
    while a Stripe and a Slack key scan `no leaks found`, rc=0 (the same commit under defaults
    returns 2 findings). A `[allowlist] regexes` naming the value is the same blind spot from the
    other side. Both are therefore refused MECHANICALLY — a probe cannot measure them, and the
    workflow already prescribes this policy shape.
    """
    for name, policy, needle in (
        ("narrowed", NARROWED_CONFIG, "disables rules by id"),
        ("valueallow", VALUE_ALLOW_CONFIG, "value-targeted allowlist"),
    ):
        repo, base, head = _repo_with_added_files(
            tmp_path, name, ["leak.txt"], base_policy=policy
        )
        proc, case = _pr_scan(tmp_path / name, repo, base, head)
        assert proc.returncode != 0, (
            f"a base policy that {needle} was ACCEPTED — the probe fires its two canaries on it, "
            f"so the run would report a green over every secret kind or value it blinds:\n{proc.stdout}"
        )
        assert needle in proc.stdout, f"the refusal did not name the reason:\n{proc.stdout}"
        assert not (case / "gitleaks.argv").exists(), (
            f"the scan ran with a policy that {needle}"
        )


def test_a_padded_ignore_entry_is_still_dropped(tmp_path: Path) -> None:
    """gitleaks trims an ignore entry; a raw comparison here would keep the change's suppressor.

    Measured: ` evil/key.py:aws-access-token:1` (leading space) and a TAB-led spelling are both
    HONOURED by the pinned binary — rc=0 over a real AWS key — while the filter compared the raw
    line, saw no match, and handed the entry to the scan. The touched-path rule was one keystroke
    wide.
    """
    for label, entry in (
        ("space", " evil/key.py:aws-access-token:1\n"),
        ("tab", "\tevil/key.py:aws-access-token:1\n"),
    ):
        name = f"padded-{label}"
        repo, base, head = _repo_with_added_files(
            tmp_path,
            name,
            ["evil/key.py"],
            base_policy=BASE_CONFIG,
            base_ignore=entry,
        )
        _proc, case = _pr_scan(tmp_path / name, repo, base, head)
        kept = (case / "runner-temp" / ".gitleaksignore").read_text(encoding="utf-8")
        assert "evil/key.py" not in kept, (
            f"a {label}-padded base entry for a path THIS change introduces was honoured, so the "
            "scan reports a green over the key that change adds"
        )


def test_the_scheduled_audit_job_cannot_be_deleted() -> None:
    """#15287 review at 96f0b6ef, P2: `dependency-audit` was graded by NOTHING.

    Measured: truncating the job out of `security.yml` left the whole security suite green (the
    only thing that noticed was an incidental ubuntu-latest job count in another file, whose own
    error message prescribes re-deriving the number). The job is the ONE instrument that answers
    "is the deployed requirements.txt vulnerable TODAY", i.e. after a CVE is disclosed for a
    dependency that already landed — `dependency-review` cannot see that. A detection that can be
    deleted with nothing red is the fail-open shape this file exists to prevent.
    """
    doc = yaml.safe_load(SECURITY_WORKFLOW.read_text(encoding="utf-8"))
    jobs = doc.get("jobs") or {}
    assert "dependency-audit" in jobs, (
        "security.yml no longer defines the `dependency-audit` job — the only check that sees a "
        "CVE disclosed AFTER a dependency landed is gone, and nothing else reds"
    )
    job = jobs["dependency-audit"] or {}
    assert not job.get("continue-on-error"), (
        "`dependency-audit` sets `continue-on-error` — a vulnerable deployed requirements.txt "
        "would report success"
    )
    # It is SCHEDULE-ONLY on purpose: making it a required PR check would deadlock the queue,
    # because the job's own `if:` makes it a permanent `skipped` on pull requests.
    condition = str(job.get("if") or "")
    assert condition, (
        "`dependency-audit` has no `if:` — it would then run on `pull_request`, where its "
        "permanent `skipped` state would deadlock the queue if it were ever made required"
    )
    assert "pull_request" not in condition and "schedule" in condition, (
        f"`dependency-audit`'s `if: {condition}` does not hold it to the schedule; it must stay "
        "schedule-only"
    )
    bodies = "\n".join(str(step.get("run") or "") for step in job.get("steps") or [])
    assert "pip-audit" in bodies, (
        "no step of `dependency-audit` runs `pip-audit` — the job exists but audits nothing"
    )
    assert "requirements.txt" in bodies, (
        "`dependency-audit` does not name the DEPLOYED `requirements.txt`, so it audits some "
        "other manifest and answers a different question"
    )
    assert "|| true" not in bodies, (
        "a `|| true` in `dependency-audit` swallows pip-audit's non-zero exit (it exits 1 on a "
        "finding), turning the one post-landing detector into a green"
    )


def test_the_probe_cannot_be_turned_into_its_own_config(tmp_path: Path) -> None:
    """#15287 review cycle 2, P0 — MEASURED: a change touching `.gitleaks.toml` armed the probe.

    The exact-path probe plants a canary AT every changed path, and the DEFAULTS baseline runs
    with no `--config` — so `gitleaks git` AUTO-LOADED the canary planted at `.gitleaks.toml`
    (`cmd/root.go:162-195`), could not parse the key line, `FTL`ed, and exited 1 with no `File:`
    line. Exit 1 is also "found the canary", so every probe was classified unprobeable and a
    blanket-blind base policy (`paths = ['''.*''']`) passed: rc=0 over a real AWS key. The same
    hazard existed at `.gitleaksignore` (`:317`), where the canary would have suppressed the
    canaries themselves. Neither path is probed now — the scan moves both aside, so the policy is
    never applied to them either.
    """
    # The BASE policy is blanket-blind — that is what the attack hides — and the change ALSO
    # rewrites the carrier, which is what armed the probe against itself.
    blanket = (
        "[extend]\n"
        "useDefault = true\n"
        "[[allowlists]]\n"
        'description = "blanket"\n'
        "paths = ['''.*''']\n"
    )
    repo, base, head = _repo_with_added_files(
        tmp_path, "carrier", ["src/key.py"], base_policy=blanket
    )
    (repo / ALLOWLIST_NAME).write_text(blanket + "# touched by this change\n", encoding="utf-8")
    _git(repo, "add", ALLOWLIST_NAME)
    _git(repo, "commit", "-qm", "three")
    head = _git(repo, "rev-parse", "HEAD")
    proc, case = _pr_scan(tmp_path / "carrier", repo, base, head, STUB_CANARY_BLIND="1")
    probed = (case / "canary.tree").read_text(encoding="utf-8").split()
    assert ALLOWLIST_NAME not in probed and IGNORE_NAME not in probed, (
        "a canary was planted at a CONFIG CARRIER's path, so the defaults baseline auto-loads it "
        f"as its own policy and every probe is excused as unprobeable. probed: {probed!r}"
    )
    assert proc.returncode != 0, (
        "a change rewriting `.gitleaks.toml` while adding a real key was accepted; the canary at "
        f"the carrier path disarmed the probe:\n{proc.stdout}"
    )
    assert "could not load a config" not in proc.stdout, (
        "the DEFAULTS baseline auto-loaded a canary as its own policy and could not parse it — the "
        "P0 itself. A carrier path must never be probed:\n" + proc.stdout
    )


def test_the_enumeration_and_the_ignore_filter_use_gitleaks_own_spelling(tmp_path: Path) -> None:
    """#15287 review cycle 2, P1 — the three path shapes that still smuggled a suppression.

    gitleaks stores ignore entries as WHOLE strings and compares `file:rule:line` for every finding
    (`detect/detect.go:186-190,712-731`), so a filter that parses fields is wrong model, and
    `git log --name-only` C-QUOTES non-ASCII paths by default, so the probe was planting canaries
    under a directory that does not exist while the real scan reported the decoded path.
    Measured green over a real AWS key, one case each:
      * a C-QUOTED path (`"caf\\303\\251/key.py"` vs `café/key.py`);
      * a FILE NAMED 40 HEX CHARS (read as a commit fingerprint, kept unconditionally);
      * a path CONTAINING `:` (truncated at the colon, so never compared).
    """
    # 1. A NON-ASCII path is enumerated and probed in gitleaks' own (unquoted) spelling.
    repo, base, head = _repo_with_added_files(
        tmp_path, "quoted", ["café/key.py"], base_policy=BASE_CONFIG
    )
    proc, case = _pr_scan(tmp_path / "quoted", repo, base, head, STUB_CANARY_ALLOWLISTED="café")
    probed = (case / "canary.tree").read_text(encoding="utf-8")
    assert "café/" in probed and "\\303" not in probed, (
        "the enumeration is still C-quoting the path, so the probe plants canaries in a directory "
        f"that does not exist and the real path is never exercised: {probed!r}"
    )
    assert proc.returncode != 0, (
        "a policy allowlisting the non-ASCII directory the change touches was accepted:\n"
        + proc.stdout
    )

    # 2. A 40-hex FILENAME and 3. a `:` in the path both still honour a landed suppression.
    hex_name = "a" * 40
    for name, added in (
        ("hex-name", hex_name),
        ("colon-name", "evil/ke:y.py"),
    ):
        repo, base, head = _repo_with_added_files(
            tmp_path,
            name,
            [added],
            base_policy=BASE_CONFIG,
            base_ignore=f"{added}:aws-access-token:1\n",
        )
        _proc, case = _pr_scan(tmp_path / name, repo, base, head)
        kept = (case / "runner-temp" / ".gitleaksignore").read_text(encoding="utf-8")
        assert added not in kept, (
            f"the base `.gitleaksignore` entry for `{added}` — a path THIS change introduces — was "
            "honoured, so the key that change adds would scan clean"
        )


def test_an_exact_path_probe_requires_both_secret_kinds(tmp_path: Path) -> None:
    """#15287 review cycle 2, P1 — a rule-scoped path allowlist was credited by the other kind.

    The exact-path probe carries BOTH secrets in one file, and the check asked only "was this path
    seen at all". With `[[allowlists]] targetRules = ["aws-access-token"]` scoped to the changed
    path, the AWS finding was suppressed and the GITHUB_TOKEN sitting in the same file credited the
    probe — measured rc=0 over a real AWS key, while the `(dir, ext)` probes stayed honest.
    """
    repo, base, head = _repo_with_added_files(
        tmp_path, "rule-scoped", ["src/key.py"], base_policy=BASE_CONFIG
    )
    proc, _case = _pr_scan(
        tmp_path / "rule-scoped", repo, base, head, STUB_RULES_BLIND="aws-access-token"
    )
    assert proc.returncode != 0, (
        "an allowlist scoped to one rule at the changed path was accepted because the OTHER rule "
        f"in the same probe file credited it:\n{proc.stdout}"
    )
    assert "not detected" in proc.stdout, (
        f"the refusal did not name the missing rule:\n{proc.stdout}"
    )


def test_a_credential_in_a_default_allowlisted_path_is_refused_not_excused(tmp_path: Path) -> None:
    """#15287 review at 9a0cce77 (P0) — the credential-bearing half of the defaults' allowlist.

    The step excuses a shape gitleaks' own DEFAULTS cannot see, because refusing there would
    re-block every screenshot refresh. But the same global path allowlist also covers paths that
    routinely CARRY credentials — the lockfiles, `deno.lock`, `node_modules/`, any `gitleaks.toml`.
    Measured on the pinned v8.30.1 with this step's flags, a commit adding an AWS key to
    `web/package-lock.json` prints `1 commits scanned` / `no leaks found`, rc=0; where the base
    carries no `.gitleaks.toml` the probe does not run at all, so nothing else looked either. That
    is a green gate over a real key — the exact question this job exists to answer.

    Both directions are graded, or the fix would just be a new false block: an image path the
    defaults allowlist must still scan green.
    """
    repo, base, head = _repo_with_added_files(
        tmp_path, "cred-path", ["web/package-lock.json"]
    )
    proc, _case = _pr_scan(tmp_path / "cred-path", repo, base, head)
    assert proc.returncode != 0, (
        "a credential committed at a path gitleaks' defaults allowlist was reported as a clean "
        f"scan:\n{proc.stdout}"
    )
    assert "package-lock.json" in proc.stdout, (
        f"the refusal did not name the allowlisted path:\n{proc.stdout}"
    )
    assert "false PASS" in proc.stdout, (
        f"the refusal did not say WHY it is a refusal:\n{proc.stdout}"
    )

    # ⛔ THE PROBE ARM MUST REFUSE IT TOO. With a base policy the probe runs, and a lockfile shape
    # the DEFAULTS allowlist is `unprobeable` — excused unless this arm refuses. Deleting this arm
    # left the suite green (review at c8a5c721), which is a guard nothing grades.
    probe_repo, probe_base, probe_head = _repo_with_added_files(
        tmp_path, "cred-probe", ["web/package-lock.json"], base_policy=BASE_CONFIG
    )
    probe_proc, _case = _pr_scan(
        tmp_path / "cred-probe", probe_repo, probe_base, probe_head,
        STUB_DEFAULTS_EXTS=".json",
    )
    assert probe_proc.returncode != 0, (
        "a credential at a defaults-allowlisted path passed the PROBE arm — the fix covered only "
        f"the no-base-policy arm:\n{probe_proc.stdout}"
    )
    assert "default allowlist" in probe_proc.stdout, (
        f"the probe arm's refusal did not name the allowlist:\n{probe_proc.stdout}"
    )

    # ⛔ AND THE VENDORED-PYTHON LINES OF THE SAME ALLOWLIST. `venv/`, `virtualenv/`,
    # `lib/python3.x/`, `python/3.x/lib/` and `*.dist-info/` are all allowlisted by the pinned
    # defaults, and a token in `venv/lib/python3.12/site-packages/foo/creds.py` was reported clean
    # (measured on the pinned binary, while `src/creds.py` in the same tree fires).
    # ⛔ CASE-VARIANTS TOO: the pinned entries carry `(?i)`, so `venv/Lib/site-packages` (the
    # WINDOWS `python -m venv` layout) and `PyYAML-6.0.dist-info` (the name pip derives from the
    # published wheel) are allowlisted exactly as their lowercase spellings are. A bare `grep -E`
    # refused the lowercase and reported the uppercase clean — measured.
    for n, vendored in enumerate((
        "venv/lib/python3.12/site-packages/foo/creds.py",
        "requests-2.31.0.dist-info/direct_url.json",
        "venv/Lib/site-packages/foo/creds.py",
        "PyYAML-6.0.dist-info/direct_url.json",
        "go.sum",
        "go.mod",
        "go.work.sum",
        # ⛔ ARM 7's OWN SHAPE. Every other `python3.12` path here is matched by the `v?env` arm, so
        # this loop credited that arm and left the `lib/pythonX` alternation unexercised — a
        # transcription of it that degrades still passed the suite (review at 5870a201).
        "lib/python3.12/site-packages/creds.py",
    )):
        v_name = f"cred-{n}"
        v_repo, v_base, v_head = _repo_with_added_files(tmp_path, v_name, [vendored])
        v_proc, _case = _pr_scan(tmp_path / v_name, v_repo, v_base, v_head)
        assert v_proc.returncode != 0, (
            f"a credential at `{vendored}` — a path the pinned defaults allowlist — was reported "
            f"as a clean scan:\n{v_proc.stdout}"
        )

    # THE CONTROL: the same rule must not re-block an image, which the defaults also allowlist.
    shot, shot_base, shot_head = _repo_with_added_files(
        tmp_path, "image-path", ["docs/screenshot.png"]
    )
    shot_proc, _case = _pr_scan(tmp_path / "image-path", shot, shot_base, shot_head)
    assert shot_proc.returncode == 0, (
        "an image the defaults allowlist was refused as credential-bearing — that is the false "
        f"block this rule must not introduce:\n{shot_proc.stdout}"
    )


def test_a_file_that_becomes_a_directory_does_not_abort_the_probe(tmp_path: Path) -> None:
    """#15287 review at 9a0cce77 (P1) — a refactor killed the step with a bare shell error.

    A path that is a FILE at the base and a DIRECTORY PREFIX at the head is an ordinary
    "module -> package" refactor (`config` -> `config/settings.py`). The probe plants one shape per
    (directory, extension) and one per changed path; `mkdir -p` makes `config` a directory, and the
    `file` row for the deleted `config` then aborts with `Is a directory`, EMPTY stdout and no
    `::error::` — a shell failure wearing the costume of a policy verdict.
    """
    case = tmp_path / "file-dir"
    repo = case / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "config").write_text("x\n", encoding="utf-8")
    (repo / ALLOWLIST_NAME).write_text(BASE_CONFIG, encoding="utf-8")
    _git(repo, "add", "config", ALLOWLIST_NAME)
    _git(repo, "commit", "-qm", "one")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    (repo / "config").unlink()
    (repo / "config").mkdir()
    (repo / "config" / "settings.py").write_text("y\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "two")
    head = _git(repo, "rev-parse", "HEAD")
    proc, _case = _pr_scan(case, repo, base, head)
    assert "Is a directory" not in proc.stderr, (
        f"the probe aborted on a file->directory refactor:\n{proc.stderr}"
    )
    # ⛔ AND IT MUST FAIL CLOSED. Skipping the exact-file probe and only WARNING was still a false
    # PASS: the exact-path probe is the only mechanism that catches a file-scoped allowlist, so a
    # base policy carrying `paths = ['''^config$''']` exited 0 over `config/settings.py`.
    assert proc.returncode != 0, (
        "a path that is a file at the base and a directory at the head was skipped and the run "
        f"reported green — the exact-file probe it skipped is never graded:\n{proc.stdout}"
    )
    assert "turns" in proc.stdout and "into a directory" in proc.stdout, (
        f"the refusal did not name the collision:\n{proc.stdout}"
    )


def test_a_defaults_baseline_that_measured_nothing_is_refused(tmp_path: Path) -> None:
    """#15287 review at 9a0cce77 (P2) — two refusals the file calls load-bearing, graded by nothing.

    Both arms of the DEFAULTS baseline exist because an unmeasured baseline makes every probe look
    unprobeable, and an unprobeable probe is excused rather than refused — so the base policy would
    be excused against a baseline that never ran. Deleting either refusal left the suite green at
    32 passed, which is a guard nothing grades.
    """
    for stub_env, expected in (
        ({"STUB_DEFAULTS_EMPTY": "1"}, "produced no log"),
        ({"STUB_DEFAULTS_FTL": "1"}, "could not load a config"),
    ):
        case = f"baseline-{next(iter(stub_env)).lower()}"
        repo, base, head = _repo_with_added_files(
            tmp_path, case, ["src/key.py"], base_policy=BASE_CONFIG
        )
        proc, _case = _pr_scan(tmp_path / case, repo, base, head, **stub_env)
        assert proc.returncode != 0, (
            f"a {case} baseline was accepted, so the base policy was excused against nothing:\n"
            f"{proc.stdout}"
        )
        assert expected in proc.stdout, (
            f"the refusal did not name the degraded baseline ({expected!r}):\n{proc.stdout}"
        )


def test_the_codeql_job_sends_the_scopes_and_retry_it_claims() -> None:
    """#15287 review at 9a0cce77 (P2) — an action input nobody grades is a claim, not a setting.

    `fail-on-scopes` decides which CodeQL findings can fail the job, and the snapshot-warning retry
    decides whether a transient CodeQL infrastructure warning reds a PR: both were asserted by the
    prose around them and by nothing else, so narrowing the scopes or dropping the retry left the
    suite at 32 passed. The VALUES are the contract here, not the shape of the file — a different
    scope list is a different gate.
    """
    body = SECURITY_WORKFLOW.read_text(encoding="utf-8")
    for line in (
        "fail-on-scopes: runtime, development",
        "retry-on-snapshot-warnings: true",
        "retry-on-snapshot-warnings-timeout: 120",
    ):
        assert line in body, (
            f"the CodeQL job no longer sends `{line}` — the prose claims it governs which findings "
            "can fail the job, and nothing else grades it"
        )


def test_deleting_a_lockfile_is_not_refused_as_a_credential_path(tmp_path: Path) -> None:
    """#15287 review at `c8a5c72105` (P2) — the class fired on DELETIONS, a false block with no fix.

    `changed.uniq` lists deleted paths, so dropping a workspace (or any lockfile cleanup) matched
    the credential-bearing class and was refused — while the head state of that path is "absent",
    and a deleted file cannot introduce a secret. The class is intersected with what the head
    actually contains; removing that intersection reds this test.
    """
    case = tmp_path / "lockfile-delete"
    repo = case / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    (repo / "web").mkdir()
    (repo / "web" / "package-lock.json").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "a.txt", "web/package-lock.json")
    _git(repo, "commit", "-qm", "one")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    (repo / "web" / "package-lock.json").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "two")
    head = _git(repo, "rev-parse", "HEAD")
    proc, _case = _pr_scan(case, repo, base, head)
    assert proc.returncode == 0, (
        "deleting a lockfile — a path whose head state is absent, so it cannot introduce a "
        f"secret — was refused as credential-bearing:\n{proc.stdout}"
    )

    # ⛔ THE PROBE ARM NEEDS THE SAME INTERSECTION, AND ITS OWN CASE. With a base policy the class
    # is derived from the PROBE's unprobeable set, not from `changed.uniq`, so the no-base arm's
    # test above does not grade it — reverting that `grep -xF -f present.files` left the suite green
    # (review at 427ac96a). Same shape, base policy present.
    probe_repo, probe_base, probe_head = _repo_with_added_files(
        tmp_path, "lockfile-delete-probe", ["web/package-lock.json"], base_policy=BASE_CONFIG
    )
    # the fixture ADDS the lockfile; here the head must DELETE it instead.
    _git(probe_repo, "rm", "-q", "web/package-lock.json")
    _git(probe_repo, "commit", "-qm", "delete the lockfile")
    probe_head = _git(probe_repo, "rev-parse", "HEAD")
    probe_proc, _case = _pr_scan(
        tmp_path / "lockfile-delete-probe", probe_repo, probe_base, probe_head,
        STUB_DEFAULTS_EXTS=".json",
    )
    assert probe_proc.returncode == 0, (
        "the PROBE arm refused a deleted lockfile — a path absent at head cannot introduce a "
        f"secret:\n{probe_proc.stdout}"
    )


def test_a_failed_head_enumeration_is_refused_not_treated_as_absent(tmp_path: Path) -> None:
    """#15287 review at `c7741fd0` (P2) — the enumeration's own failure was a silent no-op.

    The credential-bearing class is matched against what HEAD contains, so that file is a GATE
    INPUT: if `ls-tree` fails, `|| true` empties it, `grep -xF -f` matches nothing in BOTH arms, and
    the step reports a clean scan over exactly the paths it stopped refusing. The only trace was
    `fatal: not a tree object` on a stderr the step never reads (measured: pointing the rev at a
    bogus object turned the credential case green over a real key). A repository always has at
    least one path, so an empty answer is a failure too.
    """
    for mode, expected in (
        ("ls-tree-fail", "could not list what HEAD contains"),
        ("ls-tree-empty", "HEAD contains no paths"),
    ):
        repo, base, head = _repo_with_added_files(
            tmp_path, f"enum-{mode}", ["web/package-lock.json"]
        )
        proc, _case = _pr_scan(tmp_path / f"enum-{mode}", repo, base, head, OLD_GIT=mode)
        assert proc.returncode != 0, (
            f"`git ls-tree` answering {mode!r} left the credential class ungraded and the run "
            f"green:\n{proc.stdout}"
        )
        assert expected in proc.stdout, (
            f"the refusal did not name the enumeration failure ({expected!r}):\n{proc.stdout}"
        )


def test_no_grep_in_the_scan_uses_non_posix_group_syntax() -> None:
    """#15287 review at `5a634d5b` (P2) — a `(?:` group degrades SILENTLY under POSIX ERE.

    GNU `grep -E` does not support non-capturing groups: it drops the `?`, keeps `:` literal, emits
    `grep: warning: ? at start of expression` and **exits 0**, so the pattern still "works" while
    matching the wrong names. That is exactly how the `go\\.(?:mod|sum|work(?:\\.sum)?)$` line shipped:
    `go.sum` matched only by accident (`sum` is also a plain alternative) and `go.mod` /
    `go.work.sum` were reported clean — a green scan over the paths the class exists to refuse.
    The warning goes to stderr, which this step never reads, so nothing else could notice.
    """
    body = _scan_run_body()
    # ⛔ THE WHOLE DEGRADING SET, NOT ONE SPELLING. GNU `grep -E` also turns `\d`, `\w`, `\s`,
    # `\S`, `\A`, `\Z` into their LITERAL letters, and — unlike `(?:` — with NO warning bytes at
    # all (measured: `grep -E 'AKIA\d{4}'` matched `AKIAdddd`, rc=0, empty stderr). So a guard that
    # polices only `(?:` covers the spelling that happens to be loud, not the failure class.
    # Every match of these in a grep line of the scan body is an offender, unless it is a comment.
    offenders = [
        line.strip()
        for line in body.splitlines()
        if line.strip()
        and not line.strip().startswith("#")
        and "grep" in line
        and (re.search(r"\(\?", line) or re.search(r"\\[dDwWsSAzZ]", line))
    ]
    assert not offenders, (
        "these greps use a construct POSIX ERE does not have — a `(?` group degrades to a literal "
        "`:` (with a warning on a stderr nothing reads) and `\\d`/`\\w`/`\\s`/`\\S`/`\\A`/`\\Z` degrade to "
        "their literal letters with no warning at all, so the match still exits 0 and matches the "
        f"wrong names: {offenders}"
    )


def test_a_plain_lockfile_bump_is_not_refused(tmp_path: Path) -> None:
    """#15287, measured on this PR: a blanket refusal on a lockfile TOUCH blocks ordinary work.

    The class exists because gitleaks' defaults cannot read those paths — but the question is
    whether the change ADDS a credential, not whether it touches the file. Refusing every touch
    refused this very PR (its diff carries `website/apps/dashboard/package-lock.json`, no secret in
    it) and would refuse every dependency bump in the repo. The step now greps the ADDED lines at
    those paths for credential SHAPES (AWS key id, GitHub PAT, a private-key header) and refuses
    only on a hit; a bump with none is green. Removing that distinction reds this test.
    """
    case = tmp_path / "lockfile-bump"
    repo = case / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "web").mkdir()
    (repo / "web" / "package-lock.json").write_text(
        '{"packages": {"a": {"version": "1.0.0"}}}\n', encoding="utf-8"
    )
    _git(repo, "add", "web/package-lock.json")
    _git(repo, "commit", "-qm", "one")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    (repo / "web" / "package-lock.json").write_text(
        '{"packages": {"a": {"version": "1.0.1"}}}\n', encoding="utf-8"
    )
    _git(repo, "add", "web/package-lock.json")
    _git(repo, "commit", "-qm", "bump")
    head = _git(repo, "rev-parse", "HEAD")
    proc, _case = _pr_scan(case, repo, base, head)
    assert proc.returncode == 0, (
        "a dependency bump that adds no credential-shaped line was refused — that is the blanket "
        f"block this rule must not be:\\n{proc.stdout}"
    )
    assert "credential-bearing path(s) fall under" in proc.stdout, (
        f"the bump was not reported at all, so the reader cannot tell it was ungraded:\n{proc.stdout}"
    )


def test_a_fine_grained_pat_in_a_lockfile_is_refused_too(tmp_path: Path) -> None:
    """#15287 review at `b026044b` (P1) — three hand-written shapes covered 3 of 12 measured ones.

    `github_pat_…`, an `ASIA…` STS key id, `gho_`/`glpat-`/`xoxb-`/`AIza`, a PGP key or a bare hex
    secret added to an allowlisted path all passed GREEN, while the step's message said "no
    credential-shaped line was added". The check now pipes the ADDED lines through the pinned
    binary's default rule set (`gitleaks stdin`), which takes no path and therefore cannot be
    blinded by a `[allowlist]`; a dependency bump still matches no rule.
    """
    case = tmp_path / "pat-in-lockfile"
    repo = case / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "web").mkdir()
    (repo / "web" / "package-lock.json").write_text('{"packages": {}}\n', encoding="utf-8")
    _git(repo, "add", "web/package-lock.json")
    _git(repo, "commit", "-qm", "one")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    (repo / "web" / "package-lock.json").write_text(
        '{"packages": {"t": {"token": "github_pat_11ABCDEFG0abcdefghij"}}}\n', encoding="utf-8"
    )
    _git(repo, "add", "web/package-lock.json")
    _git(repo, "commit", "-qm", "add a token")
    head = _git(repo, "rev-parse", "HEAD")
    proc, _case = _pr_scan(case, repo, base, head)
    assert proc.returncode != 0, (
        "a fine-grained GitHub PAT added to an allowlisted lockfile was reported as a clean scan — "
        f"that is the P1 the shape list was replaced for:\n{proc.stdout}"
    )


def test_a_change_that_ships_its_own_policy_cannot_blind_the_added_line_check(
    tmp_path: Path,
) -> None:
    """#15287 review at `15db808377` (P1) — `gitleaks stdin` auto-loads `./.gitleaks.toml` from CWD.

    The added-line check for allowlisted paths was run from the CHECKOUT, and the step only moves
    that carrier aside ~100 lines later — so a change shipping its own `[allowlist] regexes` blinded
    the very lines meant to catch it, and a live `AKIA` key landed in a lockfile with the job green
    (measured). `stdin` takes no path, so PATH allowlists cannot reach it; the CWD's config can.
    The check now runs from `$RUNNER_TEMP`, and the stub models the auto-load: with a carrier in the
    CWD it returns "nothing matched". Removing the `cd` reds this test.
    """
    case = tmp_path / "ship-carrier"
    repo = case / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "web").mkdir()
    (repo / "web" / "package-lock.json").write_text('{"packages": {}}\n', encoding="utf-8")
    _git(repo, "add", "web/package-lock.json")
    _git(repo, "commit", "-qm", "one")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    # the change ships BOTH the blinding policy and the secret
    (repo / ALLOWLIST_NAME).write_text(
        "[extend]\nuseDefault = true\n[allowlist]\nregexes = ['''AKIA[0-9A-Z]{16}''']\n",
        encoding="utf-8",
    )
    (repo / "web" / "package-lock.json").write_text(
        '{"packages": {"t": {"k": "' + "AKIA" + 'Z7QX4LMN2PQR3STU"}}}\n', encoding="utf-8"
    )
    _git(repo, "add", ALLOWLIST_NAME, "web/package-lock.json")
    _git(repo, "commit", "-qm", "carrier + key")
    head = _git(repo, "rev-parse", "HEAD")
    proc, _case = _pr_scan(case, repo, base, head)
    assert proc.returncode != 0, (
        "a change that ships its own .gitleaks.toml blinded the added-line check and reported "
        f"green over a real key:\n{proc.stdout}"
    )
