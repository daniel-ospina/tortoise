"""The x86_64 runner installer's invariants: it sizes against measured headroom, it never lets a
runner claim an architecture (or a hosted version pin) that is not its own, and its exit codes
distinguish "retry smaller" from "the install broke".

WHY BEHAVIOURAL, NOT TEXT-SCRAPED
    A guard that greps the script for a string passes when the string moves and fails when the
    code is merely reformatted (the class agent-infra#1426 records: semantics-preserving edits win
    against text readers). So every invariant is exercised by RUNNING the installer:
      * the capacity guard, through `--dry-run` (which computes every headroom bound and stops
        before any network, token, download, or registration);
      * the label invariant, through `--print-labels`, which calls the SAME `resolve_labels` the
        install path feeds to `config.sh`;
      * the fallback read, through `--repair-labels` against a stub `gh` (the read path that
        decides whether the fallback label is attached at all);
      * the exit contract, through the refusals themselves.
    ⛔ NO TEST HERE MAY SKIP, and none may depend on the host it runs on:
      * the label tests used to skip whenever the headroom guard refused — a false PASS on a
        loaded host. `--print-labels` now runs BEFORE the arch and headroom guards, so asking
        "which labels would a runner get" cannot be gated by this box's state;
      * they also used to hard-FAIL on any non-x86_64 host (`--print-labels` exited 2 at the arch
        guard), which is this fleet's Apple-Silicon box and the five ARM64 pool runners;
      * the cpu test used to depend on disk and fork headroom, because the guards run
        forks → disk → cpu and it asserted the cpu message. Every bound is now env-overridable and
        the test bounds the other legs out of the way, so it is a pure function of the arithmetic.
    A missing installer is a COLLECTION ERROR (`raise` at import), never three skips: this file
    pins that installer's behaviour, and a green suite with zero assertions is the failure mode
    the file exists to prevent.

WHAT IS BEING PINNED
  1. `--count N` is refused (exit 2) when N runners would eat the cores the agent lanes need; the
     refusal names the arithmetic. This box is a CI runner AND an agent host, so capacity that
     starves the lanes is not capacity (#5215).
  2. The labels are `self-hosted-x64` plus `ubuntu-latest` ONLY when the fallback is engaged:
     `self-hosted-arm64` would let an x86 box serve an arm64-specific job (a false PASS, not a
     delay), and `ubuntu-<version>` is the version-pinned HOSTED label a leg needs when the pool
     cannot carry it. The fallback label is never permanent — it follows the gate's state
     (`--fallback on|off|auto`), and `auto` must NOT silently equal `on`.
  3. `auto` READS the pool's state (per page, summed) and refuses (exit 2) when it cannot, rather
     than guessing which pool to join.
  4. A dry run decides nothing and calls nothing: no token, no download, no label read.
  5. `COUNT` is validated for EVERY mode, so `--count 0 --uninstall` cannot report success having
     deregistered nothing — and `--uninstall` deletes only a directory it can PROVE is a runner
     install (`.runner` / `bin/Runner.Listener`; a lone `config.sh` is explicitly NOT proof — it is
     a common filename and a bare script that exits 0 passes `./config.sh remove`), never just
     "whatever `BASE` names".
  5b. `--uninstall` removes the systemd unit BEFORE the directory, and a unit it cannot remove
     stops that target dead: the directory and its registration are LEFT INTACT (exit 3), never
     deleted out from under an enabled unit. Every removal token is minted before the FIRST
     deletion, so a mint failure leaves every runner untouched rather than a half-uninstalled set.
  6. An unreadable bound is refused, never coerced — and `ulimit -u` = `unlimited` is a READ
     bound (infinity), not an unreadable one.
  7. The exit contract holds: 1 usage, 2 guard refused, 3 operation failed.
  8. No job name, no `runs-on:`, and no required check is touched by this change. That is a
     property of the PR diff (tools/, docs/ops/, docs/00_index.md), which no test of this file can
     see — the diff is the artifact.
  9. The arch refusal is an **INSTALL** guard, in the code and in the runbook: `--uninstall` (like
     `--status`, `--repair-labels` and `--print-labels`) runs on a host of either architecture, so
     a runner can be decommissioned from the box it was installed on.
  10. ⛔ **A REPAIR UNIONS; IT CAN NEVER REMOVE A LABEL A WORKFLOW NEEDS.** `--repair-labels` used
     to PUT exactly the set `resolve_labels` computed — a REPLACE — so every extra label on a
     runner was silently dropped. With the ARM64 pool stripped of `ubuntu-latest` (#6897) `auto`
     computes `self-hosted-x64` alone, so the repair removed the label the REQUIRED
     `python-ci-gate` aggregate is pinned to: the run sat `pending` with ZERO materialised jobs —
     no red, no green, every PR blocked with nothing to look at (measured 2026-10-27: runs
     40898791192 and 40901844458, `jobs=0`; a hand-restored label was gone within ~25 minutes,
     twice). The repair now reads the runner's CURRENT labels and PUTs `current ∪ computed`, so it
     can ADD a label and can never REMOVE one a workflow targets — EXCEPT the two named carve-outs
     the union would otherwise make permanent, each a false PASS rather than a queue delay:
     a VERSION-PINNED HOSTED label (`ubuntu-<version>`, the label a leg pins to ESCAPE this pool)
     and a FOREIGN ARCH MARKER (`self-hosted-*` other than this box's, the pre-#2327 stamp a repair
     is supposed to heal). Both are printed, and the derived `removed=[…]` list must name exactly
     them and nothing else; `ubuntu-latest` and a genuine custom label always survive.
     `--status` answers "who answers this `runs-on:` label" for the same reason: the failure it
     reports produces no check to look at.
  10b. **The version-pin carve-out is the `off` state of `CI_RUNNER_OS_LABEL`, not an unconditional
     drop** — #6897's `OVERRIDES:` marker records the revert as `CI_RUNNER_OS_LABEL=off` PLUS
     `--repair-labels`, so a repair that dropped the pin whatever the flag said performed that revert
     with no switch involved. The carve-out reads THIS RUN'S RESOLUTION, never the flag's spelling:
     `on` keeps the pin (and prints `version-pinned, kept=[…]`), `auto` keeps it ONLY on a host whose
     `/etc/os-release` reports 24.04, and `off`/unset **or a DECLINING `auto`** drops it; an
     unrecognised value is REFUSED (exit 1, before any mode runs). The keep-half is also ARCH-AWARE:
     a runner whose read-only host label says `ARM64`/`ARM` is refused, because keeping
     `ubuntu-latest` there is the measured #6897 false red rather than a queue delay.
  10c. **A label set is PARSED literally, and `relabelled` is a claim about the server.** An unquoted
     split expanded a glob-carrying label against the operator's cwd and PUT the filenames as runner
     labels (the illegal-label guard now refuses that runner); and the Set verb's 200 is read back,
     so every requested label must be in the returned set before `relabelled` is printed — a pool has
     already reported `ok=16 fail=0` for a label that was never attached (#6897).
  11. ⛔ **AN UNREAD WORKFLOW MUST NOT READ AS COVERED.** GitHub accepts `.yml` and `.yaml`, and the
     coverage reader globbed only `*.yml` — so a `.yaml` workflow was dropped silently while the
     block printed "every one has an online self-hosted answer". There are 0 `.yaml` workflows
     today, which is exactly why nothing caught it: the block's own contract is that an unread
     label never reads as healthy, one level down.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALLER = REPO_ROOT / "tools" / "install-ci-runner-x64.sh"
BASH = shutil.which("bash") or "/bin/bash"

if not INSTALLER.exists():  # pragma: no cover - a broken checkout must not read as green
    raise AssertionError(
        f"installer not found at {INSTALLER}: this file pins THAT installer's behaviour, so a "
        "missing installer is a FAIL — a module-level skip would report three skips and exit 0 "
        "with zero assertions run"
    )

# Every headroom leg EXCEPT the one under test, satisfied. The guards run forks → disk → cpu, so
# without this the disk bound can refuse first and the cpu assertion fails on a message that never
# mentions cpu (that is what a GitHub-hosted ubuntu-latest does: ~14G free on `/`, where /opt is).
# ⛔ EVERY `runs-on` FORM THE SHIPPED EXTRACTOR READS, or the counter-guard over the runbook's
# accepted-cost inventory is blind to one form again each round. TWO kinds of spelling matter:
#
#   • the KEY. Keys are NODES, not spellings — plain, single- and double-quoted all resolve to the
#     key `runs-on` (measured with PyYAML for every form below; spec 1.2.2 makes two spellings that
#     resolve equal a DUPLICATE key, which is the same statement). The same rule governs the
#     `labels:` key INSIDE a mapping, which is where the single-spelling bug survived a round
#     longer: the extractor's `keyis()` accepts `labels`, `'labels'`, `"labels"` and a space before
#     the colon, so `{group: x, "labels": [ubuntu-24.04]}` is verdict-able at rc 5 while a guard
#     matching only `\blabels:` kept the inventory green — one spelling over from the `"runs-on":`
#     half that was already fixed.
#   • the VALUE. The extractor reads FIVE forms, so a pin in any of them makes its file
#     pool-eligible: scalar, explicit key (`? runs-on` / `: value`), block sequence, block MAPPING
#     (`group:` / `labels:` keys on deeper-indented lines), and a flow `{group: …, labels: […]}`.
#     A count that sees only the plain scalar silently omits that file from the inventory.
_QUOTED_RUNS_ON = r'(?:"runs-on"|\'runs-on\'|runs-on)'
# The `labels:` key, spelled any way the extractor's `keyis(k, "labels")` accepts — including the
# space-before-colon form (`labels :`), which is valid YAML and which `keyis` reads.
_LABELS_KEY = r'(?:["\']?labels["\']?[ \t]*:[ \t]*)'
# The pin itself, and NOT its `-arm` sibling: `ubuntu-24.04-arm` is an ARM64 hosted label the
# autoscaler keeps dropping, so counting it would inflate the inventory with a leg the mitigation
# does not serve (measured: the old flow-mapping arm's `\bubuntu-24\.04\b` matched it).
_PIN_2404 = r'["\']?ubuntu-24\.04["\']?(?![-\w.])'
RUNS_ON_UBUNTU_2404_RE = (
    r'^    (?:'
    # scalar value, and the explicit-key form (a two-line construct: `? runs-on` then `: value`)
    + _QUOTED_RUNS_ON + r'[ \t]*:[ \t]+' + _PIN_2404 + r'[ \t]*$'
    + r'|\?[ \t]*' + _QUOTED_RUNS_ON + r'[ \t]*\r?\n[ \t]*:[ \t]+' + _PIN_2404 + r'[ \t]*$'
    # block sequence: the runs-on key, then one or more `- label` items (stops at the next key)
    + r'|' + _QUOTED_RUNS_ON + r'[ \t]*:\r?\n(?:[ \t]+-[^\n]*\r?\n)*?[ \t]+-[ \t]*' + _PIN_2404 + r'[ \t]*$'
    # block MAPPING: `runs-on:` then a `group:`/`labels:` key on a deeper-indented line. The repeat
    # may cross sibling lines but never another `runs-on`, so one job cannot absorb the next one's.
    + r'|' + _QUOTED_RUNS_ON + r'[ \t]*:\r?\n(?:[ \t]+(?!' + _QUOTED_RUNS_ON + r')[^\n]*\r?\n)*?'
    + r'[ \t]+' + _LABELS_KEY + r'[^\n]*' + _PIN_2404
    # flow mapping: `{group: …, labels: [ubuntu-24.04]}` (the group: prefix is consumed)
    + r'|' + _QUOTED_RUNS_ON + r'[ \t]*:[ \t]*\{[^\n}]*' + _LABELS_KEY + r'\[[^\]]*' + _PIN_2404
    + r'[^\n}]*\}[ \t]*$'
    + r')'
)

_NEUTRAL_HEADROOM = {
    "CI_RUNNER_FORKS_PER_RUNNER": "0",
    "CI_RUNNER_FORK_CAP": "1000000",
    "CI_RUNNER_DISK_PER_RUNNER_GB": "0",
    "CI_RUNNER_DISK_RESERVE_GB": "0",
    "CI_RUNNER_MEM_PER_RUNNER_GB": "0",
    "CI_RUNNER_MEM_RESERVE_GB": "0",
    # ⛔ THIS FILE CALLS ITSELF HERMETIC AND WAS NOT. It starts from `dict(os.environ)`, and this PR
    # adds a variable that CHANGES THE INSTALLER'S ANSWER — so a box (or CI job) with
    # `CI_RUNNER_OS_LABEL=on|auto` exported reded the label tests for a reason unrelated to the code
    # under test. The default arm is pinned here; each arm then sets what it means.
    "CI_RUNNER_OS_LABEL": "off",
    # ⛔ AND THE MEMORY LEG, which is the ONE headroom gate that reads the live box rather than a
    # knob: `MemAvailable` from `/proc/meminfo`. Left unpinned, every arm in this file was only green
    # on a box with >= the needed memory — a loaded 8G cell would red arms about the drop-in for a
    # reason unrelated to the drop-in, on the ARM64 fallback pool this repo documents as live
    # (`ci_runner_gate.sh` re-attaches `ubuntu-latest` to it). The seam exists for exactly this.
    "CI_RUNNER_MEM_AVAILABLE_GB": "1024",
}


def _env(base: Path, **extra: str) -> dict[str, str]:
    """A hermetic installer environment: local base dir, neutral headroom, no host state.

    `CI_RUNNER_OS_LABEL` is pinned EMPTY here, not inherited: it is the box's recorded choice about
    claiming a version-pinned hosted label, so a machine that happens to export `on` would flip the
    version-pin carve-out under every arm in this file and make the drop arm pass on the real host
    for the wrong reason. An empty value reads as `off`, which is the installer's default.
    """
    env = dict(os.environ)
    env.update(_NEUTRAL_HEADROOM)
    env.update(
        {"CI_RUNNER_REPO": "daniel-ospina/tortoise", "CI_RUNNER_BASE": str(base), "CI_RUNNER_OS_LABEL": ""}
    )
    env.update(extra)
    return env


def _run(
    *args: str, env: dict[str, str] | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess:
    """Run the installer. `cwd` matters for two arms: an unquoted label split would expand a `*`
    against the shell's working directory, so that test runs the installer FROM the directory
    holding the decoy files it would otherwise swallow — and `--status`' label-coverage read is a
    read OF THE CWD (it parses `.github/workflows`), so a case that exercises it must say where it
    stands."""
    return subprocess.run(
        [BASH, str(INSTALLER), *args],
        capture_output=True,
        text=True,
        env=env or _env(Path("/nonexistent-base")),
        cwd=None if cwd is None else str(cwd),
    )


# ── 1. the label invariant ───────────────────────────────────────────────────────────────────
def test_labels_are_this_archs_own_and_follow_the_fallback(tmp_path: Path):
    """`--fallback on` adds ONLY the gate's fallback label; `off` leaves the arch marker alone."""
    on = _run("--print-labels", "--fallback", "on", env=_env(tmp_path))
    off = _run("--print-labels", "--fallback", "off", env=_env(tmp_path))
    auto = _run("--print-labels", env=_env(tmp_path))
    for r, why in ((on, "--fallback on"), (off, "--fallback off"), (auto, "auto")):
        assert r.returncode == 0, f"{why}: {r.stderr}"
        assert r.stdout.strip(), f"{why} printed no label set: {r.stderr}"

    assert on.stdout.strip() == "self-hosted-x64,ubuntu-latest"
    assert off.stdout.strip() == "self-hosted-x64"
    # `auto` decides at install from the pool's state; it must never silently equal `on`
    assert auto.stdout.strip() == "self-hosted-x64", (
        "auto must not attach the fallback label without reading the gate's state"
    )

    for r in (on, off, auto):
        for alien in ("self-hosted-arm64", "ARM64", "ubuntu-24.04", "ubuntu-22.04"):
            assert alien not in r.stdout, f"installer would hand config.sh {alien!r}"


def test_labels_answer_regardless_of_arch_but_install_refuses_a_foreign_one(tmp_path: Path):
    """The label question depends on no host property; the INSTALL guard still refuses a foreign arch.

    Both directions are exercised on every host through the arch seam, so neither a Linux x86_64
    runner nor an Apple-Silicon dev box can disagree: `--print-labels` must answer on aarch64 (it
    used to exit 2 there, reddening the suite on the very hardware the fallback uses), and
    `--dry-run` must still refuse to install.
    """
    labels = _run("--print-labels", "--fallback", "on", env=_env(tmp_path, CI_RUNNER_ARCH="aarch64"))
    assert labels.returncode == 0, f"--print-labels must not be gated by the arch guard: {labels.stderr}"
    assert labels.stdout.strip() == "self-hosted-x64,ubuntu-latest"

    refused = _run("--count", "1", "--dry-run", env=_env(tmp_path, CI_RUNNER_ARCH="aarch64", CI_RUNNER_NCPU="16"))
    assert refused.returncode == 2, f"a non-x86_64 install must be refused: {refused.stderr}"
    assert "REFUSED" in refused.stderr and "x86_64" in refused.stderr, refused.stderr

    allowed = _run("--count", "1", "--dry-run", env=_env(tmp_path, CI_RUNNER_ARCH="x86_64", CI_RUNNER_NCPU="16"))
    assert allowed.returncode == 0, allowed.stderr


# ── 2. the capacity guard, as arithmetic ────────────────────────────────────────────────────
def test_count_is_refused_when_it_would_starve_the_agent_lanes(tmp_path: Path):
    """4 runners on 8 cores = 4x2 cores + 2 reserved = 10 > 8 → REFUSED, naming the arithmetic.

    The core count is pinned, so this is a pure function of the guard's own arithmetic on every
    host (8 cores is this fleet's box; 16 stands in for a larger one) — and the second probe proves
    the refusal is not a hardcoded `--count` ceiling.
    """
    r = _run(
        "--count", "4", "--dry-run",
        env=_env(tmp_path, CI_RUNNER_NCPU="8", CI_RUNNER_ARCH="x86_64"),
    )
    assert r.returncode == 2, f"count=4 on 8 cores must be refused: {r.stderr}"
    assert "REFUSED" in r.stderr and "cpu headroom" in r.stderr, r.stderr
    assert "4x2" in r.stderr and "this box has 8" in r.stderr, (
        f"the refusal must name the arithmetic so an operator can re-size: {r.stderr}"
    )

    ok = _run(
        "--count", "4", "--dry-run",
        env=_env(tmp_path, CI_RUNNER_NCPU="16", CI_RUNNER_ARCH="x86_64"),
    )
    assert ok.returncode == 0, f"count=4 on 16 cores must be allowed: {ok.stderr}"


# ── 3. the fallback read (`auto`), against a stub gh ────────────────────────────────────────
def _stub_gh(
    tmp_path: Path,
    stdout: str,
    rc: int = 0,
    *,
    labels: str = "self-hosted,Linux,X64",
    rows: str = "",
    detail_by_name: dict[str, str] | None = None,
    put_response: str | None = None,
) -> Path:
    """A `gh` that answers all three reads the installer makes, and logs every call.

    The three answers are dispatched on the jq expression, the only thing that distinguishes them:
      * `busy=` → the `--status` runner rows (`rows`);
      * `select(.name==` → the repair's `id<TAB>label,label,…` detail line (`labels`, or
        `detail_by_name` for a per-runner answer — a batch arm needs one runner's read to differ
        from another's);
      * anything else → the pooled reads: the ARM64 fallback count (`stdout`, the existing
        argument) and the label-coverage rows, whose fixture spelling is `name<TAB>labels` for an
        ONLINE runner or `name<TAB>status<TAB>labels` to express an OFFLINE one (`coverage` below
        fills the status in, so a fixture can only say what the installer's own projection says).
    A `-X PUT` also records the request BODY it was fed on stdin, so a test can assert the exact
    label set a repair would write — not a message about it — and answers it the way the REAL Set
    verb does: with the runner's resulting label set, which is what the repair reads back before it
    calls a write `relabelled`. `put_response` overrides that answer, which is how the arm for #6897's
    `ok=16 fail=0` false PASS is exercised (an accepted PUT whose returned set is missing a label).
    `labels` defaults to the read-only trio GitHub itself returns for any runner, which is also what
    makes the union's host-label filter observable rather than exercised on an impossible empty list.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "gh-calls.log"
    gh = bin_dir / "gh"
    # ⛔ THE COVERAGE READ CARRIES A THIRD FIELD — `.status` — BECAUSE AN OFFLINE RUNNER IS NOT
    # COVERAGE. A fixture written as `name<TAB>labels` therefore means "a runner that IS online"
    # (the state every pre-existing arm was written for), while a three-field row
    # (`name<TAB>status<TAB>labels`) is how an arm expresses an OFFLINE carrier. Normalising here
    # keeps ONE spelling in the fixtures and still answers the installer's real projection, so a
    # fixture cannot express a row the installer could not read.
    coverage = "\n".join(
        line.replace("\t", "\tonline\t", 1) if line.count("\t") == 1 else line
        for line in stdout.split("\n")
    )
    detail = f"7\t{labels}"
    if detail_by_name:
        per_name = "".join(
            f"      {shlex.quote(name)}) printf '7\\t%s\\n' {shlex.quote(value)} ;;\n"
            for name, value in detail_by_name.items()
        )
        detail_arm = (
            "  *'select(.name=='*)\n"
            "    nm=\"$(printf '%s' \"$*\" | sed -n 's/.*select(\\.name==\"\\([^\"]*\\)\").*/\\1/p')\"\n"
            "    case \"$nm\" in\n"
            f"{per_name}"
            f"      *) printf '7\\t%s\\n' {shlex.quote(labels)} ;;\n"
            "    esac ;;\n"
        )
    else:
        detail_arm = f"  *'select(.name=='*) printf '%s\\n' {shlex.quote(detail)} ;;\n"
    # ⛔ THE SET VERB'S REAL 200 IS A LABEL SET, AND THE REPAIR READS IT BACK. Echoing the body it was
    # fed is the SUCCESS case (the write took effect); `put_response` replaces that answer with the
    # false PASS #6897 measured — an accepted PUT whose returned set is missing a requested label.
    if put_response is not None:
        put_arm = f"    printf '%s\\n' {shlex.quote(put_response)}\n"
    else:
        put_arm = (
            "    printf '%s\\n' \"$(printf '%s' \"$body\" | sed -n 's/^{\"labels\":\\[\"\\(.*\\)\"\\]}$/\\1/p'"
            " | sed 's/\",\"/,/g')\"\n"
        )
    gh.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> {log}\n'
        "case \"$*\" in\n"
        "  *'-X PUT'*)\n"
        "    body=\"$(cat)\"\n"
        f'    printf \'PUT %s\\n\' "$body" >> {log}\n'
        f"{put_arm}"
        f"    exit {rc} ;;\n"
        "esac\n"
        "case \"$*\" in\n"
        f"  *'busy='*) printf '%s\\n' {shlex.quote(rows)} ;;\n"
        f"{detail_arm}"
        f"  *) printf '%s\\n' {shlex.quote(coverage)} ;;\n"
        "esac\n"
        f"exit {rc}\n"
    )
    gh.chmod(0o755)
    return bin_dir


def _put_body(stub_dir: Path) -> list[str]:
    """The label list of the LAST `-X PUT …/labels` the stub `gh` was asked to make."""
    log = (stub_dir / "gh-calls.log").read_text()
    puts = re.findall(r"PUT (\{.*\})", log)
    assert puts, f"no label PUT was attempted; the gh calls were:\n{log}"
    return json.loads(puts[-1])["labels"]


def _repair_runner(
    tmp_path: Path, *, pool: str, labels: str, put_response: str | None = None
) -> tuple[Path, dict[str, str]]:
    """An already-configured runner 1 whose CURRENT labels are `labels`, plus the stub env.

    `put_response` is the label set the Set verb's 200 will be read back as; the default (None) is
    the honest one — the labels the request asked for.
    """
    stub = _stub_gh(tmp_path / "gh", pool, labels=labels, put_response=put_response)
    (tmp_path / ".runner").write_text('{"agentName": "pi-runner-x64-1"}\n')
    env = _env(tmp_path, PATH=f"{stub}:{os.environ['PATH']}", CI_RUNNER_ARCH="x86_64")
    return tmp_path / "gh", env


def test_auto_reads_the_pools_state_and_refuses_when_it_cannot(tmp_path: Path):
    """`--fallback auto` is a READ of the ARM64 pool's current state, per page and summed.

    This is the path the install actually takes, and it had no coverage at all: `--print-labels`
    forces the `auto` short-circuit, so hardcoding the read to `on` or `off` kept the labels test
    green. `--repair-labels` calls the same `resolve_labels` WITHOUT the short-circuit, so it
    reaches `fallback_engaged` — the one place the gate's state is consulted.
    """
    engaged = _stub_gh(tmp_path / "engaged", "1")
    r = _run("--repair-labels", "--count", "1", env=_env(tmp_path, PATH=f"{engaged}:{os.environ['PATH']}"))
    assert r.returncode == 0, r.stderr
    assert "ENGAGED" in r.stderr and "labels=self-hosted-x64,ubuntu-latest" in r.stderr, r.stderr

    # two pages, one engaged (the multi-page shape the gate itself got wrong): the counts are SUMMED
    paged = _stub_gh(tmp_path / "paged", "0\n2")
    r = _run("--repair-labels", "--count", "1", env=_env(tmp_path, PATH=f"{paged}:{os.environ['PATH']}"))
    assert r.returncode == 0, r.stderr
    assert "ENGAGED" in r.stderr, f"a per-page count must be summed, not read line-by-line: {r.stderr}"

    idle = _stub_gh(tmp_path / "idle", "0")
    r = _run("--repair-labels", "--count", "1", env=_env(tmp_path, PATH=f"{idle}:{os.environ['PATH']}"))
    assert r.returncode == 0, r.stderr
    assert "not engaged" in r.stderr and "labels=self-hosted-x64" in r.stderr, r.stderr

    # unreadable is exit 2 (fail closed) — never "off", which would starve CI on a guess
    broken = _stub_gh(tmp_path / "broken", "gh: Not Found (HTTP 404)", rc=1)
    r = _run("--repair-labels", "--count", "1", env=_env(tmp_path, PATH=f"{broken}:{os.environ['PATH']}"))
    assert r.returncode == 2, f"an unreadable fallback state must be refused: {r.returncode} {r.stderr}"
    assert "REFUSED" in r.stderr and "refusing to guess" in r.stderr, r.stderr


def test_repair_dry_run_plans_the_body_the_real_run_puts(tmp_path: Path):
    """`--repair-labels --dry-run` must show the label body the repair would actually PUT.

    `resolve_labels`' `auto` branch short-circuits on `DRY=1` so an INSTALL plan works without `gh`.
    `--repair-labels` never installs and prints its resolved set as the concrete request body
    (`dry-run: would PUT <body> …`), so that short-circuit made the plan LIE: on an engaged pool the
    dry run showed `{self-hosted-x64}` while the real run sent `{self-hosted-x64,ubuntu-latest}` —
    and the runbook used to sell the repair as "syncs the fallback label to the gate's state", a
    sentence this PR corrects to the ADD-only direction (a union cannot detach the label; the gate
    does that, and `--repair-labels --fallback off` is now refused with exit 2).
    Repair mode
    calls `need gh` before `resolve_labels`, so reading the state in a dry run costs nothing.

    Non-vacuity: with the short-circuit still keyed on `DRY` alone, the first assertion reds (no
    "ENGAGED", and the planned body lacks `ubuntu-latest`).
    """
    engaged = _stub_gh(tmp_path / "engaged", "1")
    # `_env(tmp_path)` makes tmp_path the runner base, so instance 1 lives in it
    (tmp_path / ".runner").write_text('{"agentName": "pi-runner-x64-1"}\n')
    env = _env(tmp_path, PATH=f"{engaged}:{os.environ['PATH']}", CI_RUNNER_ARCH="x86_64")

    plan = _run("--repair-labels", "--count", "1", "--dry-run", env=env)
    assert plan.returncode == 0, plan.stderr
    assert "ENGAGED" in plan.stderr, (
        f"a repair plan must read the gate's state, not defer it to an install that never happens: {plan.stderr}"
    )
    planned = re.search(r"would PUT (\{.*\}) to runner", plan.stderr)
    assert planned, plan.stderr

    done = _run("--repair-labels", "--count", "1", env=env)
    assert done.returncode == 0, done.stderr
    assert planned.group(1) == '{"labels":["self-hosted-x64","ubuntu-latest"]}', (
        f"the plan must name the body the repair would PUT on an engaged pool: {planned.group(1)}"
    )
    assert "self-hosted-x64,ubuntu-latest" in done.stderr, (
        f"the real run sends that same set: {done.stderr}"
    )


# ── 3b. a repair UNIONS — it can never remove a label a workflow needs ───────────────────────
#: The pool label set a repair must get RIGHT in both directions, shared by every arm below so the
#: arms cannot drift into exercising different sets. Same spelling as
#: `tests/test_runner_autoscale.py::POOL_LABELS_WITH_VERSION_PINS` — ONE invariant, two writers
#: (`--repair-labels` and `_preserve_labels`), so the two must drop and keep the same labels.
POOL_LABELS = (
    "self-hosted,Linux,X64,self-hosted-x64,ubuntu-latest,ubuntu-24.04,ubuntu-24.04-arm,"
    "gpu,ubuntu-2204-tools"
)


def test_repair_on_a_runner_that_already_carries_the_label_keeps_it(tmp_path: Path):
    """Case 1: a runner that already carries `ubuntu-latest` still carries it after a repair — along
    with every genuine CUSTOM label it carries.

    The pre-fix repair PUT exactly the computed set, so an already-correct runner was re-stamped
    with whatever the resolver happened to compute and any label it did not compute was dropped.
    `gpu` below is that witness: a custom label no resolver computes — under a REPLACE it disappears
    from the body, which is the whole defect in one line. `ubuntu-2204-tools` is the boundary
    witness: it merely STARTS `ubuntu-<digits>` and is not a hosted label, so the version-pin
    carve-out (the next arm) must not eat it.
    """
    stub, env = _repair_runner(
        tmp_path,
        pool="1",
        labels="self-hosted,Linux,X64,self-hosted-x64,ubuntu-latest,gpu,ubuntu-2204-tools",
    )

    r = _run("--repair-labels", "--count", "1", env=env)
    assert r.returncode == 0, r.stderr
    assert "ENGAGED" in r.stderr, r.stderr          # here the computed set DOES include the label
    put = _put_body(stub)
    assert "ubuntu-latest" in put, put
    assert set(put) == {"self-hosted-x64", "ubuntu-latest", "gpu", "ubuntu-2204-tools"}, put
    # the host-owned trio is read back on every runner and cannot be PUT (HTTP 422), so it is
    # filtered out of the body — and PRINTED, not silently dropped
    assert "host-owned, not sent=[self-hosted,Linux,X64]" in r.stderr, r.stderr
    assert "removed=[]" in r.stderr, f"a union must remove nothing here: {r.stderr}"


def test_a_version_pinned_hosted_label_is_dropped_never_made_permanent(tmp_path: Path):
    """⛔ THE UNION'S NAMED CARVE-OUT (a): `ubuntu-<version>` is DROPPED, not carried forward.

    A literal union makes every out-of-band version pin PERMANENT, and that reverses a recorded
    decision (not just a style choice): `docs/ops/ci-runner-x64.md:95-99` —
    "`_preserve_labels` DROPS the whole class on re-registration … so an attachment survives a
    repair that re-applies it (`--repair-labels` keeps only the box's own label, and only where
    **this run's resolution** claims it — `on`, or `auto` on a host whose `/etc/os-release` reports
    24.04; a DECLINING `auto` drops it with the rest of the family) and does NOT
    survive a re-registration". `tools/runner_autoscale.py::_preserve_labels` already drops the
    family
    (`VERSION_PINNED_HOSTED_LABEL`), so a union that kept it would leave the two writers with
    OPPOSITE policies for the same label set, both green.

    Why it matters — the label is what a leg pins to ESCAPE this pool: `test-slow`, `workflow-lint`,
    `finding-provenance` and `mirror-images` name it because they need the hosted image's PATH and
    a fresh egress IP. A runner serving it is not a queue delay, it is a FALSE PASS on a bare box
    (measured 2026-10-24: 38 of 39 `finding-provenance` failures on `pi-runner-vm-*`, exit 127,
    `gh: command not found` — `tests/test_runner_tool_contract.py:5-12`).

    ⛔ `ubuntu-24.04-arm` is the same class, not a near-miss: GitHub publishes it as a hosted label,
    so a job naming it escapes this pool exactly as a bare pin does. `ubuntu-latest` is NOT in the
    class (it carries no version) and is always kept.

    Non-vacuity: with the carve-out removed (the plain union at the previous head) both pins appear
    in the PUT and the set assertion reds.
    """
    stub, env = _repair_runner(tmp_path, pool="1", labels=POOL_LABELS)

    r = _run("--repair-labels", "--count", "1", env=env)
    assert r.returncode == 0, r.stderr
    put = _put_body(stub)
    assert set(put) == {"self-hosted-x64", "ubuntu-latest", "gpu", "ubuntu-2204-tools"}, (
        "a repair must never hand this pool a version-pinned HOSTED label: every job pinned to it "
        f"is then served by the pool it pinned to escape: {put}"
    )
    assert "ubuntu-24.04" not in put and "ubuntu-24.04-arm" not in put, put
    # the removal is PRINTED (a silent drop is the same defect wearing the other mask)…
    assert "version-pinned, not kept=[ubuntu-24.04,ubuntu-24.04-arm]" in r.stderr, r.stderr
    # …and the derived removal list agrees, so nothing else is being removed behind the carve-out
    assert "removed=[ubuntu-24.04,ubuntu-24.04-arm]" in r.stderr, r.stderr
    assert "alien-arch, not kept=[]" in r.stderr, r.stderr


def test_a_foreign_arch_marker_is_dropped_so_the_repair_still_heals(tmp_path: Path):
    """⛔ THE UNION'S NAMED CARVE-OUT (b): a `self-hosted-*` marker that is NOT this box's is DROPPED.

    `is_host_label` deliberately excludes `self-hosted-x64`/`self-hosted-arm64` (they are CUSTOM
    labels GitHub lets you remove), so a literal union leaves `self-hosted-arm64` on an x86 box —
    the measured pre-#2327 stamp (`docs/ops/ci-runner-x64.md:626-628`) — and the runbook still sells
    `--repair-labels` as the manual heal that "re-applies this arch's marker"
    (`docs/ops/ci-runner-x64.md:915-916`). Keeping
    the alien marker makes an arm64-specific job routable to an x86 box and produce a wrong
    artifact: a false PASS, not a queue delay (this file's own header).
    `tools/runner_autoscale.py::_preserve_labels` re-derives the arch marker rather than preserving
    any `self-hosted-*`, for exactly this reason.

    Non-vacuity: with the carve-out removed (the plain union at the previous head) `self-hosted-arm64`
    is in the PUT and `removed=[]` claims nothing was dropped.
    """
    stub, env = _repair_runner(
        tmp_path,
        pool="0",
        labels="self-hosted,Linux,X64,self-hosted-x64,self-hosted-arm64,ubuntu-latest",
    )

    r = _run("--repair-labels", "--count", "1", env=env)
    assert r.returncode == 0, r.stderr
    put = _put_body(stub)
    assert "self-hosted-arm64" not in put, (
        f"an x86 runner must never advertise the arm64 pool: {put}"
    )
    assert set(put) == {"self-hosted-x64", "ubuntu-latest"}, put
    assert "alien-arch, not kept=[self-hosted-arm64]" in r.stderr, r.stderr
    assert "removed=[self-hosted-arm64]" in r.stderr, r.stderr
    assert "version-pinned, not kept=[]" in r.stderr, r.stderr


@pytest.mark.parametrize("marker", ["Self-Hosted-Arm64", "SELF-HOSTED-ARM64"])
def test_a_mixed_case_foreign_arch_marker_is_dropped_too(tmp_path: Path, marker: str):
    """⛔ THE FOREIGN-ARCH CARVE-OUT IS CASE-INSENSITIVE, AND IT USED TO NOT BE.

    GitHub's own words, docs.github.com "apply labels": **"Labels are case-insensitive."** So a
    mixed-case spelling is not a different label — `Self-Hosted-Arm64` answers a lower-case
    `runs-on: self-hosted-arm64` exactly as the lower-case marker does, and the false PASS this
    carve-out exists to prevent (an arm64 job won by an x86 box, a wrong artifact) is unchanged by
    the spelling. The pre-fix pattern (`case "$1" in self-hosted-*)`) therefore let the marker
    escape: it was not `alien-arch, not kept`, not in `removed=`, and the PUT attached it — the
    repair reporting success over a false arch claim.

    Unlike `is_host_label`, case-insensitivity is CORRECT here and this arm is the boundary between
    the two: the host-owned names are vendor-fixed spellings (and filtering one of those WOULD be a
    removal), while `self-hosted-<arch>` is a CUSTOM label whose spelling is whatever created it.

    Non-vacuity: with the pre-fix exact-case pattern the marker survives into the PUT, so both the
    set assertion and the `removed=` line red.
    """
    stub, env = _repair_runner(
        tmp_path,
        pool="0",
        labels=f"self-hosted,Linux,X64,self-hosted-x64,{marker},ubuntu-latest",
    )

    r = _run("--repair-labels", "--count", "1", env=env)
    assert r.returncode == 0, r.stderr
    put = _put_body(stub)
    assert marker not in put, (
        f"a mixed-case arm64 marker is the SAME label to GitHub, so an x86 runner must not keep "
        f"it: {put}"
    )
    assert set(put) == {"self-hosted-x64", "ubuntu-latest"}, put
    assert f"alien-arch, not kept=[{marker}]" in r.stderr, r.stderr
    assert f"removed=[{marker}]" in r.stderr, r.stderr


def test_the_version_pin_carve_out_obeys_the_boxes_own_choice(tmp_path: Path):
    """⛔ THE VERSION-PIN CARVE-OUT IS A FLAG'S `off` STATE, NOT AN UNCONDITIONAL DROP.

    #6897's `OVERRIDES:` marker suspends the version-pin invariant and measures the departure as
    APPLIED (2026-10-29: 7 of 7 x64 runners carry `ubuntu-24.04`), and it records the REVERT as
    `CI_RUNNER_OS_LABEL=off` **plus** `--repair-labels`. A repair that dropped the pin whatever the
    flag said therefore reached that revert with NO SWITCH INVOLVED: the next manual heal would undo
    an owner departure the operator had opted this box into, printing a warning about a label the
    box was asked to claim. So the flag is read, under the same name and values the install-side
    contract uses (#10275), and the four arms below are the whole truth table:

      * `on`     → the pin THIS BOX CAN CLAIM (`ubuntu-24.04`) is KEPT and printed as
                   `version-pinned, kept=[…]`; the rest of the family — `ubuntu-24.04-arm`, an
                   ARM64 image — stays DROPPED and is printed on `not kept=` / `removed=`;
      * `auto` on a host whose `/etc/os-release` reports 24.04 → same (the box claims one);
      * `auto` on any OTHER host (22.04, non-Linux) → DROPPED. The DECLINE is the answer: the
                   repair reads the RESOLUTION (`$OS_LABELS`), not the flag's spelling;
      * unset    → dropped (the pre-departure invariant `_preserve_labels` also enforces);
      * `yes`    → REFUSED before any mode runs (exit 1). The flag is validated ONCE, before the
                   dispatch, so an unrecognised value cannot reach this carve-out at all — the
                   pre-#10275 code read it as `off`, which made a typo look like a working revert.

    ⛔ THE DECLINING-`auto` ARMS ARE THE POINT OF THIS TEST AT THIS HEAD (#10275). The carve-out
    used to read `case "${CI_RUNNER_OS_LABEL:-off}" in on|auto)`, i.e. the FLAG SPELLING, so a box
    that had just printed `os-label: auto DECLINED — … ubuntu-24.04 not claimed` went on to KEEP the
    pin and re-PUT it — and a repair only UNIONS, so that claim the box had itself declined became
    PERMANENT until an operator ran an explicit `off` repair. `--status`, in the same script,
    already read the resolution for the identical flag and reported the pool as NOT asked. The
    `auto` arms therefore set BOTH seams (`CI_RUNNER_OS_NAME` / `CI_RUNNER_OS_RELEASE`): without
    them the arm only ever exercised whatever host the suite happens to run on, which is insensitive
    to the one property `auto` is defined by and cannot tell "reads the resolution" from "ignores
    the resolution".

    ⛔ THE KEEP IS NARROWED TO `$OS_LABEL`, NOT THE WHOLE CLASS. `resolve_os_label` can only ever
    emit `ubuntu-24.04`, and a label names an IMAGE: keeping `ubuntu-24.04-arm` on an x86_64 runner
    is the false-architecture claim this file's header forbids, and it diverges from the sibling
    writer `runner_autoscale.py::_preserve_labels` (which drops the whole family on every arch). A
    repair UNIONS, so a kept pin is permanent — the narrowing has to happen in the repair or not at
    all.

    Non-vacuity: with the flag ignored (an unconditional drop, the shape review rejected) the `on`
    arm reds on the PUT set and on the `kept=` line; with the flag inverted (an unconditional keep)
    the unset arm reds on `ubuntu-24.04` appearing in the PUT; with the keep widened back to the
    whole family the `on` arm reds on `ubuntu-24.04-arm` appearing in the PUT and on the `kept=`
    line; and with the pre-fix FLAG-SPELLING read (`case "${CI_RUNNER_OS_LABEL:-off}" in on|auto)`)
    the declining-`auto` arms red on the PUT set, on `kept=[]`, on `not kept=` and on `removed=` —
    measured against the pre-fix code at `b5ff9b24a`.
    """
    rel24 = tmp_path / "os-release-24"
    rel24.write_text('NAME="Ubuntu"\nVERSION_ID="24.04"\n')
    rel22 = tmp_path / "os-release-22"
    rel22.write_text('NAME="Ubuntu"\nVERSION_ID="22.04"\n')

    # `on`, and `auto` on a host that REPORTS the pinned release: the box has opted in, so the pin
    # it can actually claim survives — and ONLY it
    for value, seams in (
        ("on", {}),
        ("auto", {"CI_RUNNER_OS_NAME": "Linux", "CI_RUNNER_OS_RELEASE": str(rel24)}),
    ):
        stub, env = _repair_runner(tmp_path / f"opt-{value}", pool="1", labels=POOL_LABELS)
        env["CI_RUNNER_OS_LABEL"] = value
        env.update(seams)
        r = _run("--repair-labels", "--count", "1", env=env)
        assert r.returncode == 0, r.stderr
        put = _put_body(stub)
        assert "ubuntu-24.04" in put, (
            f"CI_RUNNER_OS_LABEL={value} is the box's recorded state, and this host CLAIMS the pin "
            f"— a repair must not strip it: {put}"
        )
        assert "ubuntu-24.04-arm" not in put, (
            f"keeping `ubuntu-24.04-arm` PUTs an ARM64 image claim onto an x86_64 runner — the "
            f"false-architecture claim the whole file forbids: {put}"
        )
        assert "version-pinned, kept=[ubuntu-24.04]" in r.stderr, r.stderr
        assert "version-pinned, not kept=[ubuntu-24.04-arm]" in r.stderr, r.stderr
        assert "removed=[ubuntu-24.04-arm]" in r.stderr, (
            f"dropping the arm64 spelling is a REMOVAL and must be printed as one: {r.stderr}"
        )
        assert "NOT KEPT: 'ubuntu-24.04-arm'" in r.stderr, (
            f"the reason must be printed, not left to be inferred from `not kept=`: {r.stderr}"
        )
        # …and the log says WHICH reading decided it, so it cannot disagree with `--status`
        assert "resolved claim=ubuntu-24.04" in r.stderr, r.stderr

    # ⛔ A DECLINING `auto` IS THE SAME ANSWER AS `off`: the resolution claimed nothing, so nothing is
    # kept — even though the runner already carries the pin, and even though the FLAG spelling is
    # still `auto`. Keeping it here is what makes a declined claim permanent.
    for case, seams in (
        ("rel-22.04", {"CI_RUNNER_OS_NAME": "Linux", "CI_RUNNER_OS_RELEASE": str(rel22)}),
        ("not-linux", {"CI_RUNNER_OS_NAME": "Darwin"}),
    ):
        stub, env = _repair_runner(tmp_path / f"declined-{case}", pool="1", labels=POOL_LABELS)
        env["CI_RUNNER_OS_LABEL"] = "auto"
        env.update(seams)
        r = _run("--repair-labels", "--count", "1", env=env)
        assert r.returncode == 0, r.stderr
        assert "DECLINED" in r.stderr, (
            f"the premise of this arm is that `auto` DECLINED on this host: {r.stderr}"
        )
        put = _put_body(stub)
        assert not {"ubuntu-24.04", "ubuntu-24.04-arm"} & set(put), (
            f"`auto` declined on this host, so the box claimed nothing — a repair that keeps (and "
            f"re-PUTs) the pin makes a claim the box itself declined PERMANENT, and it is the false "
            f"PASS the carve-out exists to stop: {put}"
        )
        assert "version-pinned, kept=[]" in r.stderr, r.stderr
        assert "version-pinned, not kept=[ubuntu-24.04,ubuntu-24.04-arm]" in r.stderr, r.stderr
        assert "removed=[ubuntu-24.04,ubuntu-24.04-arm]" in r.stderr, (
            f"the drop is a REMOVAL and must be printed as one: {r.stderr}"
        )
        assert "resolved claim=none" in r.stderr, (
            f"the `removed=` line must print the resolution that decided the carve-out — printing "
            f"the flag alone is how the log agreed with the writer even where it was wrong: "
            f"{r.stderr}"
        )

    # unset (and an explicit `off`): the pre-departure invariant — the pin is dropped and printed
    for value in ("", "off"):
        stub, env = _repair_runner(tmp_path / f"off-{value or 'unset'}", pool="1", labels=POOL_LABELS)
        env["CI_RUNNER_OS_LABEL"] = value
        r = _run("--repair-labels", "--count", "1", env=env)
        assert r.returncode == 0, r.stderr
        put = _put_body(stub)
        assert not {"ubuntu-24.04", "ubuntu-24.04-arm"} & set(put), put
        assert "version-pinned, kept=[]" in r.stderr, r.stderr
        assert "resolved claim=none" in r.stderr, r.stderr

    # an unrecognised value NEVER REACHES the carve-out: the flag is validated once, before every
    # mode, so this is a usage error with nothing read and nothing PUT.
    stub, env = _repair_runner(tmp_path / "bogus", pool="1", labels=POOL_LABELS)
    env["CI_RUNNER_OS_LABEL"] = "yes"
    r = _run("--repair-labels", "--count", "1", env=env)
    assert r.returncode == 1, (r.returncode, r.stderr)
    assert "must be off|on|auto" in r.stderr, r.stderr
    log = stub / "gh-calls.log"
    assert not log.exists() or not re.search(r"PUT ", log.read_text()), (
        f"a refused value must change nothing, but gh was asked to relabel: "
        f"{log.read_text() if log.exists() else '<no gh call at all>'}"
    )


def test_the_repair_refuses_an_arm64_runner_instead_of_keeping_ubuntu_latest_on_it(tmp_path: Path):
    """⛔ THE KEEP-HALF IS ARCH-BLIND, WHICH RE-CREATES #6897's OWN DEFECT ON ARM64.

    A repair can be run from any host and against any install, so a runner registered on an arm64
    box reaches this loop too. The union keeps `ubuntu-latest` ON PRINCIPLE — and on an arm64 runner
    that keep is the exact measured false red (an arm64 box wins an `ubuntu-latest` job and dies in
    "Set up job" on a codeload timeout, one shard per run), the reason the ARM pool was stripped in
    the first place. The read-only host label GitHub derives from the HOST (`ARM64`/`ARM`) is the one
    witness a caller cannot spoof, so such a runner is REFUSED (exit 3, nothing written) and the
    batch contract still holds: no PUT, no `relabelled`, and the message names the label.

    Non-vacuity: without the guard the arm PUTs `{ubuntu-latest,self-hosted-x64}` onto the arm64
    registration and exits 0 — measured on the pre-fix loop, `before=[…,self-hosted-arm64,
    ubuntu-latest]` → `after=[ubuntu-latest,self-hosted-x64]`, `removed=[self-hosted-arm64]`.
    """
    stub, env = _repair_runner(
        tmp_path, pool="1", labels="self-hosted,Linux,ARM64,self-hosted-arm64,ubuntu-latest"
    )
    r = _run("--repair-labels", "--count", "1", env=env)
    assert r.returncode == 3, (
        "an arm64 registration must be refused (exit 3 = operation failed), never relabelled as an "
        f"x86 runner: {r.returncode}\n{r.stderr}"
    )
    assert "host label 'ARM64'" in r.stderr, r.stderr
    log = (stub / "gh-calls.log").read_text()
    assert "PUT " not in log, f"nothing may be written to an arm64 runner: {log}"


def test_a_label_with_a_glob_character_is_refused_never_expanded_into_cwd_filenames(tmp_path: Path):
    """⛔ AN UNQUOTED LABEL SPLIT IS A PATHNAME EXPANSION, AND IT WROTE THE CWD INTO A RUNNER'S LABELS.

    Every loop that walks a label set expands `$(… | tr ',' ' ')` UNQUOTED, so a label carrying `*`
    is expanded against the operator's working directory before the loop sees it. The vendor's PUT
    schema declares no pattern — the `[A-Za-z0-9._-]` charset is server-side only — so nothing stops
    one arriving. Measured on the pre-fix loop, run from a directory holding two files:
    `current=…,DECOY-*` → `after=[self-hosted-x64,DECOY-1.txt,DECOY-2.log]`, `removed=[]`, PUT
    accepted: the operator's filenames became the runner's labels, and the block's own "a removal
    must be visible" guarantee could not show it.

    With the split literal the label reaches the illegal-label guard and REFUSES that runner (exit 3,
    no PUT). `DECOY-1.txt` is a legal label, which is what makes the injected form invisible to every
    other guard in the block.
    """
    (tmp_path / "DECOY-1.txt").write_text("decoy\n")
    (tmp_path / "DECOY-2.log").write_text("decoy\n")
    stub, env = _repair_runner(
        tmp_path, pool="1", labels="self-hosted,Linux,X64,self-hosted-x64,DECOY-*"
    )
    r = _run("--repair-labels", "--count", "1", env=env, cwd=tmp_path)
    assert r.returncode == 3, f"a glob-carrying label must refuse the runner: {r.returncode}\n{r.stderr}"
    assert "is not a legal runner label" in r.stderr, r.stderr
    log = (stub / "gh-calls.log").read_text()
    assert "PUT " not in log, f"no body may be built from an expanded label set: {log}"
    assert "DECOY-1.txt" not in log, f"the cwd leaked into the request: {log}"


def test_a_custom_label_that_only_looks_host_owned_survives_the_filter(tmp_path: Path):
    """⛔ `is_host_label` IS CASE-SENSITIVE ON PURPOSE, AND NOTHING TESTED IT.

    Filtering a label out of the PUT body IS a removal — the one thing this block must never do — so
    the host-owned filter matches GitHub's EXACT spellings only. A case-insensitive matcher (the
    obvious "cleanup", e.g. `tr '[:upper:]' '[:lower:]'` comparisons) would also swallow an
    operator's own `linux` or `x64` label and delete it from the runner on the next repair, silently:
    both are ordinary custom labels, and the filtered list is only PRINTED, never a refusal.

    Non-vacuity: with a case-insensitive `is_host_label` the PUT drops `linux` and the set assertion
    reds (measured line-neutral mutant: `case "$(printf '%s' "$1" | tr 'A-Z' 'a-z')"`).
    """
    stub, env = _repair_runner(
        tmp_path, pool="1", labels="self-hosted,Linux,X64,self-hosted-x64,linux,gpu"
    )
    r = _run("--repair-labels", "--count", "1", env=env)
    assert r.returncode == 0, r.stderr
    put = _put_body(stub)
    assert "linux" in put, f"a CUSTOM label spelled like a host label must survive: {put}"
    assert set(put) == {"self-hosted-x64", "ubuntu-latest", "linux", "gpu"}, put
    # only GitHub's own spellings are filtered, and they are printed rather than silently dropped
    assert "host-owned, not sent=[self-hosted,Linux,X64]" in r.stderr, r.stderr


def test_a_put_that_is_accepted_but_not_reflected_is_never_called_relabelled(tmp_path: Path):
    """⛔ `relabelled` MUST BE A CLAIM ABOUT THE SERVER, NOT ABOUT THE PUT'S EXIT STATUS.

    This pool has already reported `set_labels ok=16 fail=0` while the label it said it had attached
    was still absent (#6897) — the false PASS this whole block exists to prevent is precisely a write
    that is ACCEPTED and not applied. The Set verb's own 200 carries the runner's resulting label set,
    so the repair reads it back and requires every label it asked for to be in it; a mismatch is exit
    3 with the returned set in the warning, and NO `relabelled` line.

    Non-vacuity: with the read-back removed (the pre-fix `>/dev/null 2>&1` + exit status) this arm
    exits 0 and prints `relabelled …` over a label set the server did not reflect.
    """
    stub, env = _repair_runner(
        tmp_path,
        pool="1",
        labels="self-hosted,Linux,X64,self-hosted-x64,gpu",
        put_response="self-hosted,Linux,X64,self-hosted-x64",
    )
    r = _run("--repair-labels", "--count", "1", env=env)
    assert r.returncode == 3, (
        "an accepted PUT whose returned set is missing the labels must not read as success: "
        f"{r.returncode}\n{r.stderr}"
    )
    assert "relabelled" not in r.stderr, f"nothing was relabelled, so nothing may say so: {r.stderr}"
    assert "did NOT take effect" in r.stderr, r.stderr
    assert "gpu" in r.stderr and "ubuntu-latest" in r.stderr, r.stderr
    _put_body(stub)  # the PUT was attempted; only the CLAIM is withheld


def test_the_computed_set_is_never_empty_which_is_what_makes_the_empty_union_guard_dead():
    """⛔ THE EMPTY-UNION GUARD IS KEPT AND UNREACHABLE, AND THIS PINS THE PROPERTY THAT MAKES IT SO.

    The guard refuses to PUT `{"labels":[]}` — which the vendor documents as "remove all custom
    labels", i.e. the full strip this block exists to stop. Its condition is `after` empty, and
    `after ⊇ LABELS`, so it can only fire if the COMPUTED set is empty. `resolve_labels` always emits
    at least `$ARCH_LABEL` in every mode, so the guard is dead code at this head: a witness for it
    would have to fake a state the resolver cannot produce, which is why the honest test is this one.
    It is the check that makes the guard's presence (rather than its deletion) defensible, and it
    reds the moment a future edit lets `resolve_labels` emit nothing — which is the day the guard
    starts earning its line.
    """
    for mode in ("on", "off", "auto"):
        r = _run("--print-labels", "--fallback", mode)
        assert r.returncode == 0, f"--fallback {mode} must resolve: {r.stderr}"
        labels = [label for label in r.stdout.strip().split(",") if label]
        assert labels, f"--fallback {mode} computed an EMPTY label set: {r.stdout!r}"
        assert "self-hosted-x64" in labels, (mode, labels)


def test_a_computed_set_that_omits_the_label_cannot_remove_it(tmp_path: Path):
    """Case 2 (the negative case, and the one that blocked every PR).

    The computed set OMITS `ubuntu-latest` (the ARM64 pool does not carry it — it was stripped on
    the evidence in #6897 — so `--fallback auto` resolves to `self-hosted-x64` alone) and the label
    on the runner STILL survives, unchanged, because the repair unions instead of replacing.

    This is exactly the measured stall: the repair stripped the label from all 7 x64 runners, the
    REQUIRED `python-ci-gate` aggregate (`runs-on: ubuntu-latest`) never got a runner, and the run
    sat `pending` with ZERO materialised jobs — no red and no green on any PR head (runs
    40898791192 / 40901844458). A label restored by hand through the API was gone within ~25
    minutes, twice, because the next repair replaced the set again.

    Non-vacuity: restore the replace (`body` built from `$LABELS`, or skip the `current` loop) and
    the first assertion reds — `ubuntu-latest` is absent from the PUT.
    """
    stub, env = _repair_runner(tmp_path, pool="0", labels=POOL_LABELS)

    r = _run("--repair-labels", "--count", "1", env=env)
    assert r.returncode == 0, r.stderr
    computed = re.search(r"labels=([^\s]+)", r.stderr)
    assert computed and computed.group(1) == "self-hosted-x64", (
        f"this case is only meaningful while the computed set OMITS the label: {r.stderr}"
    )
    put = _put_body(stub)
    assert "ubuntu-latest" in put, f"a repair must not be able to remove the required gate's label: {put}"
    assert set(put) == {"self-hosted-x64", "ubuntu-latest", "gpu", "ubuntu-2204-tools"}, put
    # the before/after sets are printed BEFORE the PUT, so a removal is visible, never inferred
    assert (
        "before=[self-hosted,Linux,X64,self-hosted-x64,ubuntu-latest,ubuntu-24.04,ubuntu-24.04-arm,gpu,ubuntu-2204-tools]"
        in r.stderr
    ), r.stderr
    assert "after =[self-hosted-x64,ubuntu-latest,gpu,ubuntu-2204-tools]" in r.stderr, r.stderr
    before = re.search(r"before=\[(.*?)\]", r.stderr).group(1).split(",")
    after = re.search(r"after =\[(.*?)\]", r.stderr).group(1).split(",")
    # ⛔ Every label a runner carried survives EXCEPT the two carved-out classes — a version pin and
    # a foreign arch marker may go (that is the point), nothing else may.
    carved_out = {
        lab for lab in before if re.fullmatch(r"ubuntu-[0-9]+(?:\.[0-9]+)*(?:-arm)?", lab, re.IGNORECASE)
    }
    assert set(before) - {"self-hosted", "Linux", "X64"} - carved_out <= set(after), (
        f"no label outside the two named carve-outs may disappear: {before} → {after}"
    )
    assert "removed=[]" not in r.stderr, (
        f"the derivation must REPORT the carved-out removals rather than claim a clean union: {r.stderr}"
    )


def test_an_unreadable_label_set_is_refused_never_replaced(tmp_path: Path):
    """A failed label READ must not degrade into the old REPLACE.

    The tempting fallback — "the read failed, use the computed set" — is the exact defect behind a
    different door: it drops `ubuntu-latest` on a transport error, with only the error to show for
    it. So the repair refuses THIS RUNNER (nothing written) and never reaches the PUT.

    ⛔ THE CODE IS 3, NOT 2, and that is deliberate: 2 promises "nothing was downloaded, registered
    or removed", which a `--count N` batch cannot promise once an earlier runner's PUT has
    succeeded. The pre-fix loop met the analogous per-runner condition (`not found in the repo's
    runners`) with `say WARNING; rc=3; continue`, and the three guards inside this loop keep that
    shape (the batch arm below is the proof for the mixed case).

    Non-vacuity: the pre-union script had no label read at all, and the pre-fix-code control flow
    exits 0 here having PUT the computed set — the `returncode == 3` assertion reds on both.
    """
    stub, env = _repair_runner(tmp_path, pool="0", labels="")

    r = _run("--repair-labels", "--count", "1", env=env)
    assert r.returncode == 3, f"an unreadable label set must be a per-runner refusal: {r.returncode} {r.stderr}"
    assert "WARNING: cannot read the current labels" in r.stderr, r.stderr
    assert not re.search(r"PUT \{", (stub / "gh-calls.log").read_text()), "nothing may be written"


def test_a_per_runner_guard_skips_that_runner_and_the_batch_still_runs(tmp_path: Path):
    """⛔ A GUARD INSIDE THE REPAIR LOOP REFUSES **THIS RUNNER**, NEVER THE BATCH.

    `die` exits the whole script. With `--count 2`, runner 1's `PUT …/labels` can already have
    succeeded when runner 2 hits a guard — and the caller would receive exit 2, whose contract is
    "Nothing was downloaded, registered or removed", for a run that relabelled a runner. That is
    the shape `test_a_failed_delete_reports_an_operation_failure_not_a_clean_removal` exists to
    forbid on the destructive path, and it is why the loop's three guards say WARNING + `rc=3` +
    `continue` instead of `die`.

    Non-vacuity: with the guard still a `die … 2`, the returncode is 2 and runner 1's PUT is the
    last thing that happens — both assertions below red.
    """
    stub = _stub_gh(
        tmp_path / "gh",
        "0",
        labels="self-hosted,Linux,X64,self-hosted-x64,ubuntu-latest",
        # runner 2's label read comes back EMPTY — the unreadable-set guard
        detail_by_name={"pi-runner-x64-2": ""},
    )
    (tmp_path / ".runner").write_text('{"agentName": "pi-runner-x64-1"}\n')
    second = Path(str(tmp_path) + "-2")   # `runner_dir 2` is `$CI_RUNNER_BASE-2`
    second.mkdir()
    (second / ".runner").write_text('{"agentName": "pi-runner-x64-2"}\n')
    env = _env(tmp_path, PATH=f"{stub}:{os.environ['PATH']}", CI_RUNNER_ARCH="x86_64")

    r = _run("--repair-labels", "--count", "2", env=env)
    assert r.returncode == 3, f"a per-runner refusal is 3, never 2: {r.returncode} {r.stderr}"
    assert "relabelled pi-runner-x64-1" in r.stderr, r.stderr
    assert "WARNING: cannot read the current labels of pi-runner-x64-2" in r.stderr, r.stderr
    puts = re.findall(r"PUT (\{.*\})", (tmp_path / "gh" / "gh-calls.log").read_text())
    assert len(puts) == 1, f"runner 1 is relabelled, runner 2 is skipped: {puts}"
    assert "relabelled pi-runner-x64-2" not in r.stderr, r.stderr


def test_repair_refuses_fallback_off_because_a_union_cannot_detach(tmp_path: Path):
    """⛔ AN EXPLICIT `--fallback off` ON THE REPAIR PATH IS REFUSED, NOT ACCEPTED-AND-IGNORED.

    The union never subtracts, so this invocation cannot do the one thing it asks for. On a healthy
    hosted day the gate's state IS `off`, `resolve_labels` computes `self-hosted-x64` alone — and
    the path before this refusal kept `ubuntu-latest`, printed `removed=[]`, said `relabelled …` and
    exited 0. An operator following the runbook's "detach by hand" step was told the label was
    gone while it was still attached, which is the silently-wrong manual heal the runbook exists to
    prevent against. Exit 2 is the honest code and it is taken BEFORE any read or PUT, so its
    "nothing was changed" promise is literally true; the refusal names the verb that CAN detach.

    Non-vacuity: pre-refusal this invocation exits 0 and PUTs `{self-hosted-x64,ubuntu-latest}`, so
    the `returncode == 2` assertion reds.
    """
    stub, env = _repair_runner(
        tmp_path,
        pool="0",
        labels="self-hosted,Linux,X64,self-hosted-x64,ubuntu-latest",
    )

    refused = _run("--repair-labels", "--count", "1", "--fallback", "off", env=env)
    assert refused.returncode == 2, f"a union cannot detach: {refused.returncode} {refused.stderr}"
    assert "REFUSED" in refused.stderr and "--fallback off" in refused.stderr, refused.stderr
    assert "DELETE" in refused.stderr and "labels/ubuntu-latest" in refused.stderr, (
        f"the refusal must name the verb that can detach the label: {refused.stderr}"
    )
    log = stub / "gh-calls.log"
    assert not log.exists() or not re.search(r"PUT \{", log.read_text()), "nothing may be written"

    # `--fallback on` still repairs: the refusal covers only the direction a union cannot take.
    allowed = _run("--repair-labels", "--count", "1", "--fallback", "on", env=env)
    assert allowed.returncode == 0, allowed.stderr
    assert "ubuntu-latest" in _put_body(stub), _put_body(stub)


# ── 3b. the OS-release label: the deadlock escape, opt-in and honest about declining ────────
def test_the_os_label_is_opt_in_and_no_fallback_arm_can_drop_it(tmp_path: Path):
    """`CI_RUNNER_OS_LABEL=on` adds `ubuntu-24.04` on EVERY `--fallback` arm; the default adds none.

    The default arm is the #6897 decision (`test_labels_are_this_archs_own_and_follow_the_fallback`
    pins it as the shipped behaviour). What is pinned HERE is the other half nobody executed: the
    opt-in, and the invariant that makes it an OS FACT rather than a fallback state — `--fallback
    off` must not be able to drop it, because a runner that drops it leaves `workflow-lint` and
    `test-slow (a–e)` unschedulable and `python-ci-gate` is never dispatched (every PR BLOCKED).

    Mutation: append `$OS_LABELS` inside the `off` arm only -> the third case lacks it -> RED.
    Mutation: return early from `resolve_labels` after the `--fallback` case -> RED.
    """
    on = _run("--print-labels", "--fallback", "on", env=_env(tmp_path, CI_RUNNER_OS_LABEL="on"))
    assert on.returncode == 0, on.stderr
    assert on.stdout.strip() == "self-hosted-x64,ubuntu-latest,ubuntu-24.04", on.stdout

    # ⛔ THE ONE INVARIANT THE FEATURE RESTS ON: the OS fact rides every arm.
    off = _run("--print-labels", "--fallback", "off", env=_env(tmp_path, CI_RUNNER_OS_LABEL="on"))
    assert off.returncode == 0, off.stderr
    assert off.stdout.strip() == "self-hosted-x64,ubuntu-24.04", (
        f"`--fallback off` must not drop the OS fact: {off.stdout}"
    )

    # The default is `off`: the shipped behaviour still keeps the #6897 pin.
    default = _run("--print-labels", "--fallback", "off", env=_env(tmp_path))
    assert "ubuntu-24.04" not in default.stdout, default.stdout

    # ⛔ AND THE DEFAULT IS THE ONE WITH THE VARIABLE ABSENT — not merely the one where it says
    # `off`. `_env` now sets `CI_RUNNER_OS_LABEL=off` explicitly (the suite is hermetic), so without
    # this case the suite could only prove that `off` behaves, and a flip of the DEFAULT would pass
    # every assertion here. This is the #6897 pin itself: a fresh box must claim nothing.
    unset = _env(tmp_path)
    unset.pop("CI_RUNNER_OS_LABEL", None)
    for args in (("--print-labels", "--fallback", "off"), ("--print-labels", "--fallback", "on")):
        r = _run(*args, env=unset)
        assert r.returncode == 0, r.stderr
        assert "ubuntu-24.04" not in r.stdout, (
            f"the DEFAULT flipped: a box with no CI_RUNNER_OS_LABEL exported claimed the "
            f"version-pinned label ({args}): {r.stdout}"
        )


def test_auto_claims_the_os_label_only_when_the_host_reports_that_release(tmp_path: Path):
    """`auto` derives the label from the HOST, and SAYS SO when it declines.

    `auto` used to decline in total silence: a 22.04 box, a container with no `/etc/os-release`, or
    a macOS lane got a label set without `ubuntu-24.04` and no signal — indistinguishable from
    "opted out", on the one property (the host's release) that decides whether the escape applies.
    The recommended spelling must not be the quiet one. Both reads are seams (`CI_RUNNER_OS_NAME`,
    `CI_RUNNER_OS_RELEASE`) for the same reason `CI_RUNNER_ARCH` is: the box that reads this code is
    not the box being guarded.

    Mutation: return 0 silently in the declined arms -> the DECLINED assertions red -> RED.
    Mutation: drop the `VERSION_ID` comparison -> the 22.04 case claims the label -> RED.
    """
    rel24 = tmp_path / "os-release-24"
    rel24.write_text('NAME="Ubuntu"\nVERSION_ID="24.04"\n')
    rel22 = tmp_path / "os-release-22"
    rel22.write_text('NAME="Ubuntu"\nVERSION_ID="22.04"\n')

    derived = _run(
        "--print-labels",
        env=_env(
            tmp_path,
            CI_RUNNER_OS_LABEL="auto",
            CI_RUNNER_OS_NAME="Linux",
            CI_RUNNER_OS_RELEASE=str(rel24),
        ),
    )
    assert derived.returncode == 0, derived.stderr
    assert derived.stdout.strip() == "self-hosted-x64,ubuntu-24.04", (
        f"auto on a 24.04 box must claim the OS fact: {derived.stdout}"
    )
    assert "DECLINED" not in derived.stderr, derived.stderr

    wrong_release = _run(
        "--print-labels",
        env=_env(
            tmp_path,
            CI_RUNNER_OS_LABEL="auto",
            CI_RUNNER_OS_NAME="Linux",
            CI_RUNNER_OS_RELEASE=str(rel22),
        ),
    )
    assert wrong_release.returncode == 0, wrong_release.stderr
    assert wrong_release.stdout.strip() == "self-hosted-x64", wrong_release.stdout
    assert "DECLINED" in wrong_release.stderr and "$OS_LABEL" not in wrong_release.stderr, (
        "a declining `auto` must say why, not return 0 in silence: " f"{wrong_release.stderr}"
    )
    assert "22.04" in wrong_release.stderr, wrong_release.stderr

    not_linux = _run(
        "--print-labels",
        env=_env(tmp_path, CI_RUNNER_OS_LABEL="auto", CI_RUNNER_OS_NAME="Darwin"),
    )
    assert not_linux.returncode == 0, not_linux.stderr
    assert not_linux.stdout.strip() == "self-hosted-x64", not_linux.stdout
    assert "DECLINED" in not_linux.stderr and "not Linux" in not_linux.stderr, not_linux.stderr


def test_an_unrecognised_os_label_value_is_refused_in_every_mode(tmp_path: Path):
    """A typo is a USAGE error (exit 1) in every mode — including `--status`, where it is looked for.

    The refusal used to live inside `resolve_os_label`, which only install / repair / --print-labels
    reach. `--status` never calls it, so `CI_RUNNER_OS_LABEL=true --status` exited 0 with no
    complaint — and `--status` is exactly the mode an operator runs AFTER setting the flag to
    VERIFY the escape is applied. A fail-open in the one place the answer is read. The check is now
    hoisted beside `--count`, so all four modes refuse before doing anything.

    Mutation: move the `case` back inside `resolve_os_label` -> `--status` exits 0/3, not 1 -> RED.
    """
    for args in (
        ("--print-labels",),
        ("--status",),
        ("--uninstall",),
        ("--repair-labels",),
        ("--count", "1", "--dry-run"),
    ):
        r = _run(*args, env=_env(tmp_path, CI_RUNNER_OS_LABEL="true"))
        assert r.returncode == 1, f"{args} must refuse a typo as a usage error: {r.returncode} {r.stderr}"
        assert "CI_RUNNER_OS_LABEL must be off|on|auto" in r.stderr, (args, r.stderr)


def test_the_log_names_the_label_set_that_is_actually_registered(tmp_path: Path):
    """The `fallback:` line must print the FINAL set — the one `config.sh` gets, OS label included.

    `$OS_LABELS` is appended at the END of `resolve_labels`, and the two `say` lines printed
    `$LABELS` before that — so one run logged `labels=self-hosted-x64,ubuntu-latest` and registered
    `…,ubuntu-24.04` four lines later, and the runbook quotes the log line as recorded output. An
    operator reading the log for the mitigation saw it absent and concluded the flag had not applied.

    Mutation: revert either `say` to `$LABELS` alone -> the assertion reds -> RED.
    """
    engaged = _stub_gh(tmp_path / "engaged", "1")
    (tmp_path / ".runner").write_text('{"agentName": "pi-runner-x64-1"}\n')
    env = _env(
        tmp_path,
        PATH=f"{engaged}:{os.environ['PATH']}",
        CI_RUNNER_ARCH="x86_64",
        CI_RUNNER_OS_LABEL="on",
    )
    r = _run("--repair-labels", "--count", "1", "--dry-run", env=env)
    assert r.returncode == 0, r.stderr
    logged = re.search(r"labels=(\S+)", r.stderr)
    assert logged, r.stderr
    assert "ubuntu-24.04" in logged.group(1), (
        f"the logged label set is not the one that would be registered: {r.stderr}"
    )


# ── 3c. label-coverage: the instrument that must not lie in either direction ────────────────
def _repo_with_workflows(tmp_path: Path, body: str, suffix: str = ".yml") -> Path:
    repo = tmp_path / "repo"
    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    (wf / f"w{suffix}").write_text(body)
    return repo


def test_label_coverage_distinguishes_did_not_look_from_looked_and_found(tmp_path: Path):
    """Exit 4 for an EMPTY READ, 0 when the read happened, 5 when a label has NO answer.

    Two separate predicates, neither implied by the other: the directory may be missing (no read at
    all), or it may exist and yield zero labels (a `uses:`-only workflow). Exit 0 used to cover BOTH
    "every label covered" and "a required label has no runner", so `--status && …` could not tell
    the state that blocks every PR from the one that does not — a verdict, and it is bad, is exit 5.

    Mutation: drop either exit-4 arm -> the corresponding case exits 0 -> RED.
    Mutation: return 0 on `uncovered` -> the 5 case reds -> RED.
    """
    bindir = _stub_gh(tmp_path / "gh", "r1\tself-hosted-x64,ubuntu-latest")

    no_dir = tmp_path / "no-dir"
    no_dir.mkdir()
    r = _run("--status", env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}"), cwd=no_dir)
    assert r.returncode == 4, (r.returncode, r.stderr)
    assert "read NOTHING" in r.stderr, r.stderr

    # `.yaml` is as real as `.yml` (GitHub accepts both): a `uses:`-only caller yields zero labels.
    uses_only = _repo_with_workflows(
        tmp_path, "jobs:\n  call:\n    uses: org/repo/.github/workflows/x.yml@main\n", suffix=".yaml"
    )
    r = _run("--status", env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}"), cwd=uses_only)
    assert r.returncode == 4, (r.returncode, r.stderr)
    assert "found NO runs-on label" in r.stderr, r.stderr

    # A covered label: the read happened, the pool answers it. Exit 0.
    covered = _repo_with_workflows(
        tmp_path,
        "jobs:\n"
        "  a:\n    runs-on: ubuntu-latest\n    steps: []\n"
        # ⛔ A COMMENT IS NOT A `runs-on:` LINE. Counted, this printed a false ⛔ UNCOVERED for a
        # label no workflow asks for (and this tree's own comments name real labels).
        "  # legacy: runs-on: windows-2022\n"
        "  b:\n    runs-on: ubuntu-latest  # note: runs-on: macos-14\n    steps: []\n",
        suffix=".yaml",
    )
    r = _run("--status", env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}"), cwd=covered)
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert "ubuntu-latest = 1 of 1" in r.stderr, r.stderr
    assert "windows-2022" not in r.stderr and "macos-14" not in r.stderr, (
        f"comment prose was counted as a required label: {r.stderr}"
    )

    # The incident state: a REQUIRED label the pool IS ASKED to serve and nobody answers. A verdict,
    # and it is bad -> 5. ⛔ `CI_RUNNER_OS_LABEL=on` IS PART OF THE FIXTURE: `--status` reads the
    # operator's intent (the same `resolve_os_label` the install path uses) before it verdicts a bare
    # pin, because with the flag at its shipped default `off` a zero-answer `ubuntu-24.04` cannot be
    # NAMED — it is the pin OR erosion to zero, and one shell cannot tell them apart. See the
    # flag-off control below.
    uncovered = _repo_with_workflows(tmp_path / "u", "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps: []\n")
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=uncovered,
    )
    assert r.returncode == 5, (r.returncode, r.stderr)
    assert "0 of 1 online self-hosted runner(s)" in r.stderr, r.stderr
    # ⛔ THE REMEDY MUST NAME ITS PRECONDITION: `--repair-labels` PUTs a WHOLE set, so the bare
    # command (variable unset ⇒ `off`) removes the mitigation while the operator means to fix it.
    assert "CI_RUNNER_OS_LABEL=on" in r.stderr and "REMOVES the mitigation" in r.stderr, r.stderr
    # ⛔ AND THE REMEDY MUST NOT PRESCRIBE A SIDE OF AN OPEN DECISION. Reaching exit 5 means the pool
    # is ALREADY asked to serve the label, so the command repeats the operator's own spelling and
    # never re-derives `on` (which would silently widen an `auto` install).
    assert "This pool IS asked to serve them" in r.stderr, r.stderr

    # ⛔ THE MIRROR — AND THE FALSE CLEAR THIS FIX REMOVES. With `CI_RUNNER_OS_LABEL` at its shipped
    # default (`off`, and `_env` pins that), a pool that answers NO `ubuntu-24.04` used to be
    # reported as **"that is the #6897 pin applied correctly, NOT the incident state"**, exit 0 —
    # and the runbook tells the operator to verify with the BARE `--status`, where the variable is
    # unset. But `n == 0` cannot distinguish "never asked" (the pin, nothing to do) from "asked and
    # gone" (erosion to zero — the incident, and the exact event the `⚠️ PARTIAL` arm exists to see
    # coming one fill at a time). Naming the harmless reading was a fail-open in the BLOCKING
    # direction: the default invocation cleared precisely the erosion this block exists to surface.
    # The honest output is the measurement plus the ambiguity, and never an assertion of one side.
    r = _run("--status", env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}"), cwd=uncovered)
    assert r.returncode == 0, (
        f"the pinned configuration (#6897, flag off) is not the incident state: {r.stderr}"
    )
    assert "0 of 1 online self-hosted runner(s)" in r.stderr, r.stderr
    assert "#6897 pin applied correctly" in r.stderr, r.stderr
    assert "⛔ UNCOVERED" not in r.stderr, r.stderr
    # Mutation (the pre-fix code): print only the harmless reading -> RED, both below.
    assert "never asked" in r.stderr and "asked and gone" in r.stderr, (
        f"a zero answer under an unset flag must name BOTH readings, not assert the pin: {r.stderr}"
    )
    assert "NOT the incident state" not in r.stderr, (
        f"a shell's flag cannot rule out erosion to zero — that assertion is the fail-open: {r.stderr}"
    )
    # The verdict is still ONE read away, and the report says so without claiming it applied anything.
    assert "CI_RUNNER_OS_LABEL=on" in r.stderr and "read-only" in r.stderr, r.stderr

    # ⛔ AND THE INVOCATION THE RUNBOOK ACTUALLY DOCUMENTS IS THE ONE WITH THE VARIABLE ABSENT, not
    # the one where it says `off`. `_env` pins `off` explicitly (the suite is hermetic), so without
    # this case the suite proves only that `off` behaves — and `off`/absent is exactly the pair the
    # shipped default lives in. Same assertion: the ambiguity, never the pin asserted as the state.
    bare = _env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}")
    bare.pop("CI_RUNNER_OS_LABEL", None)
    r = _run("--status", env=bare, cwd=uncovered)
    assert r.returncode == 0, r.stderr
    assert "never asked" in r.stderr and "NOT the incident state" not in r.stderr, (
        f"the bare `--status` the runbook tells an operator to verify with must not name the pin "
        f"as the state: {r.stderr}"
    )

    # ⛔ AN EMPTY POOL IS NOT ONE RUNNER. `awk` counts RECORDS, and an empty pool feeds it exactly
    # one empty record, so the denominator was `total=1` and an empty pool reported
    # `0 of 1 online self-hosted runner(s)` — a fabricated runner, in the block whose doctrine is "an empty
    # read is not a coverage verdict". The count the script already had (`grep -c .` → 0) is now the
    # denominator it prints. Mutation: stop passing `pool_total` to the awk -> `0 of 1` -> RED.
    empty_pool = _stub_gh(tmp_path / "empty", "")
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{empty_pool}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=_repo_with_workflows(tmp_path / "e", "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps: []\n"),
    )
    assert r.returncode == 5, (r.returncode, r.stderr)
    assert "0 of 0 online self-hosted runner(s)" in r.stderr, (
        f"an empty pool must report 0 runners, not a fabricated one: {r.stderr}"
    )
    # CONTROL — the same empty pool with the flag OFF is a report, so the 5 above is caused by the
    # intent read and not by the empty pool (the two arms are independent predicates).
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{empty_pool}:{os.environ['PATH']}"),
        cwd=_repo_with_workflows(tmp_path / "e2", "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps: []\n"),
    )
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert "0 of 0 online self-hosted runner(s)" in r.stderr, r.stderr


def test_label_coverage_refuses_a_workflow_it_cannot_read(tmp_path: Path):
    r"""⛔ A WORKFLOW THE READ COULD NOT OPEN IS `exit 4`, NEVER A SILENTLY DROPPED FILE.

    The extraction was a raw glob with `2>/dev/null`, which discarded grep's per-file read error: a
    workflow that could not be OPENED contributed NOTHING, the surviving files still produced a row
    set, no `!` was emitted, and the block printed a clean verdict and exited 0 over the one file it
    had failed to read. Measured: an unreadable workflow naming `ubuntu-24.04` beside a readable
    `ubuntu-latest` → `ubuntu-24.04` appeared NOWHERE in the report and `--status` exited 0; the same
    tree with the mode restored → rc 5. That is the incident state this block exists to surface,
    cleared through the one path its three exit-4 arms cannot see: they all inspect what the read
    PRODUCED, never whether every file was read at all.

    ⛔ GREP'S rc ALONE CANNOT DECIDE IT, which is why the checkpoint is the enumeration: with only
    `*.yml` present the literal `.yaml` glob makes grep exit 2 for a reason that is NOT a read
    failure (measured `grep-rc=2`), so a blanket `|| exit 4` would red the ordinary tree. The
    predicate is "every ENUMERATED file could be opened" — the `[ -f ]`-per-path enumerator the
    pre-rewrite script had and this one replaced with a glob.

    Mutation: restore the glob + `2>/dev/null` → this exits 0 over a file it never read → RED.
    """
    bindir = _stub_gh(tmp_path / "gh", "r1\tself-hosted-x64,ubuntu-latest")
    env = _env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on")

    # A `.yml` entry that is NOT a regular file cannot be opened by any user, root included — so this
    # arm states the same predicate as the permission case below without depending on the test uid.
    repo = tmp_path / "repo"
    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "aa-not-a-file.yml").mkdir()
    (wf / "zz-readable.yml").write_text("jobs:\n  b:\n    runs-on: ubuntu-latest\n    steps: []\n")
    r = _run("--status", env=env, cwd=repo)
    assert r.returncode == 4, (r.returncode, r.stderr)
    assert "cannot READ" in r.stderr and "aa-not-a-file.yml" in r.stderr, r.stderr

    # The shape the review measured: a readable file silently ABSORBS the one it could not open.
    # Skipped under root, where a mode bit is not a fence — never asserted vacuously.
    if os.geteuid() != 0:
        repo2 = tmp_path / "repo2"
        wf2 = repo2 / ".github" / "workflows"
        wf2.mkdir(parents=True)
        (wf2 / "aa-unreadable.yml").write_text("jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps: []\n")
        (wf2 / "zz-readable.yml").write_text("jobs:\n  b:\n    runs-on: ubuntu-latest\n    steps: []\n")
        (wf2 / "aa-unreadable.yml").chmod(0o000)
        try:
            r = _run("--status", env=env, cwd=repo2)
        finally:
            (wf2 / "aa-unreadable.yml").chmod(0o644)
        assert r.returncode == 4, (r.returncode, r.stderr)
        assert "cannot READ" in r.stderr, r.stderr
        # CONTROL: the same tree, readable, measures BOTH labels — so the 4 above is caused by the
        # unreadable file and not by the fixture.
        r = _run("--status", env=env, cwd=repo2)
        assert r.returncode in (0, 5), (r.returncode, r.stderr)
        assert "ubuntu-24.04" in r.stderr and "ubuntu-latest" in r.stderr, r.stderr


def test_label_coverage_refuses_a_runs_on_in_flow_position(tmp_path: Path):
    r"""⛔ A `runs-on` IN FLOW POSITION IS REFUSED, NOT CLEARED — `a: {runs-on: …}` is valid YAML.

    The opener only ever saw a line that STARTS with `runs-on:`, so a job written as a flow mapping
    opened no block, `keyseen` never incremented, the END rule had nothing to report, and the block
    CLEARED. Measured on a fixture whose other workflow named `ubuntu-latest`: the `ubuntu-24.04`
    leg was absent from the report entirely and the read exited 0. GitHub parses the JOB MAPPING, not
    the formatting, so the leg is real and this instrument is the only thing that would notice it.

    This pass does not carry flow-position keys, so counting them is what turns "invisible" into
    "refused" — the same content-not-prefix rule the quoted-key and explicit-key spellings were
    added for: a form the pass cannot read is refused rather than allowed to clear the rest.

    Mutation: revert `keylike()` to the line-start spellings only → rc 0 with no `ubuntu-24.04` row
    → RED.
    """
    bindir = _stub_gh(tmp_path / "gh", "r1\tself-hosted-x64,ubuntu-latest")
    repo = tmp_path / "repo"
    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "a.yml").write_text(
        "jobs:\n"
        "  a: {runs-on: ubuntu-24.04, steps: [{run: echo hi}]}\n"
        "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=repo,
    )
    assert r.returncode == 4, (r.returncode, r.stderr)
    assert "could not read 1 runs-on: block(s)" in r.stderr, r.stderr


def test_label_coverage_matches_labels_case_insensitively(tmp_path: Path):
    r"""⛔ A LABEL IS CASE-INSENSITIVE — GitHub matches runner labels that way.

    The carrier match (`a[i]==want`), the class regexes and the shell-side identity compare all keyed
    on the EXACT spelling, so a workflow naming `Ubuntu-24.04` beside a pool whose runners carry
    `ubuntu-24.04` printed `Ubuntu-24.04 = 0 of 7`, fell to the `*)` class arm ("Not a label this
    pool serves … a report, not a block") and exited 0 — the incident state, cleared, on a spelling
    Actions treats as identical. This file already relies on the case-insensitivity elsewhere (the
    repair block records that `Self-Hosted-Arm64` / `SELF-HOSTED-ARM64` ARE the arm64 marker,
    `_preserve_labels` tests with `grep -qiE`, and `tools/runner_autoscale.py` uses
    `re.IGNORECASE`), which made this read the only case-SENSITIVE member of the family.

    The fold lives in `emit()` — the one choke point every documented `runs-on` form goes through —
    so the label set, the carrier match, the class arms and `lab_asked` all see one spelling.

    Mutation: drop `v = tolower(v)` from `emit()` → the mixed-case arms RED (0 of 1 / rc 0 instead
    of covered / rc 5).
    """
    # A pool that answers the lowercase spelling only: `ubuntu-24.04` on ONE online x64 runner.
    bindir = _stub_gh(tmp_path / "gh", "r1\tself-hosted-x64,ubuntu-24.04")

    # (a) The mixed-case REQUIRED label is MEASURED, not reported as somebody else's label.
    covered = _repo_with_workflows(
        tmp_path / "c",
        "jobs:\n  a:\n    runs-on: Ubuntu-24.04\n    steps: []\n  b:\n    runs-on: UBUNTU-LATEST\n    steps: []\n",
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=covered,
    )
    assert "ubuntu-24.04 = 1 of 1" in r.stderr, r.stderr
    assert "ubuntu-latest = 0 of 1" in r.stderr, r.stderr
    assert "Not a label this pool serves" not in r.stderr, r.stderr
    assert r.returncode == 0, (r.returncode, r.stderr)

    # (b) And the fold does not CLEAR the incident state: the same mixed-case pin against a pool with
    # NO carrier is still the verdict it is in lowercase. Without the fold `lab_asked` was 0 (the
    # identity compare failed on case), so this arm exited 0 — a false clear in the blocking
    # direction, on the one spelling Actions normalises away.
    empty = _stub_gh(tmp_path / "empty", "r1\tself-hosted-x64,ubuntu-latest")
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{empty}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=_repo_with_workflows(
            tmp_path / "e", "jobs:\n  a:\n    runs-on: Ubuntu-24.04\n    steps: []\n"
        ),
    )
    assert r.returncode == 5, (r.returncode, r.stderr)
    assert "0 of 1 online self-hosted runner(s)" in r.stderr, r.stderr


def test_label_coverage_counts_only_online_carriers(tmp_path: Path):
    """⛔ A CARRIER THAT IS OFFLINE IS NOT AN ANSWER — `online` is a GATE, not a decoration.

    GitHub's own runner-status definition: `Offline` means "the runner is not connected to GitHub",
    so it cannot be handed a job. The coverage read used to project `(name, labels)` only, so the
    exact incident this block exists to surface was reported GREEN: 7 carriers of `ubuntu-24.04`,
    every one offline, printed `ubuntu-24.04 = 7 of 7 runner(s)`, no `⚠️ PARTIAL`, and exit 0 even
    under `CI_RUNNER_OS_LABEL=on` — i.e. "`python-ci-gate` never dispatched, every PR blocked"
    reported as covered. It also inflated the denominator, so the PARTIAL arm added in this PR
    (the only read that sees erosion before the last carrier goes) could not fire for a
    partially-offline pool.

    Runners go offline routinely — `runner_autoscale.py::converge` re-registers DEAD/ORPHANED ones —
    so this is a state, not an edge case.

    Mutation: drop `.status` from the coverage projection (the pre-fix read) -> the first arm below
    prints `7 of 7` and exits 0 -> RED. Count offline carriers in `n` (or in `denom`) -> the first
    and second arms RED.
    """
    repo = _repo_with_workflows(
        tmp_path / "cov", "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps: []\n"
    )

    # ── the incident: every carrier exists, none of them is connected ────────────────────────
    offline_pool = _stub_gh(
        tmp_path / "gh-offline",
        "\n".join(
            f"o{i}\toffline\tself-hosted,Linux,X64,self-hosted-x64,ubuntu-24.04"
            for i in range(1, 8)
        ),
    )
    r = _run(
        "--status",
        env=_env(
            tmp_path, PATH=f"{offline_pool}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"
        ),
        cwd=repo,
    )
    assert r.returncode == 5, (
        f"a label whose every carrier is OFFLINE has no answer, so the verdict is `bad`: "
        f"{(r.returncode, r.stderr)}"
    )
    assert "7 of 7" not in r.stderr, (
        f"seven offline runners are not seven answers — this is the false green: {r.stderr}"
    )
    assert "0 of 0 online self-hosted runner(s) answer it" in r.stderr, r.stderr
    assert "7 runner(s) in the pool are not `online`, 7 of them carrying ubuntu-24.04" in r.stderr, (
        f"the offline carriers must be printed as CONTEXT, so the measurement is readable: {r.stderr}"
    )
    assert "⛔ UNCOVERED" in r.stderr, r.stderr

    # ── the erosion shape: one online runner that CANNOT answer, one offline one that can ────
    # Pre-fix this printed `ubuntu-24.04 = 1 of 2 runner(s) — ⚠️ PARTIAL` and exited 0: the only
    # carrier was disconnected, and the label had no answer at all.
    mixed = _stub_gh(
        tmp_path / "gh-mixed",
        "on1\tonline\tself-hosted-x64\noff1\toffline\tself-hosted-x64,ubuntu-24.04",
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{mixed}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=repo,
    )
    assert r.returncode == 5, (r.returncode, r.stderr)
    assert "ubuntu-24.04 = 0 of 1 online self-hosted runner(s) answer it" in r.stderr, (
        f"the denominator counts the runners that COULD answer — the online one, not the offline "
        f"carrier: {r.stderr}"
    )
    assert "1 runner(s) in the pool are not `online`, 1 of them carrying ubuntu-24.04" in r.stderr, (
        r.stderr
    )

    # ── CONTROL: the fix is not "everything is red" ─────────────────────────────────────────
    # One ONLINE carrier is coverage, and an offline runner that does NOT carry the label must not
    # inflate the denominator either (`1 of 1`, never `1 of 2`).
    live = _stub_gh(
        tmp_path / "gh-live",
        "on1\tonline\tself-hosted,Linux,X64,self-hosted-x64,ubuntu-24.04\n"
        "on2\toffline\tself-hosted-x64",
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{live}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=repo,
    )
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert "ubuntu-24.04 = 1 of 1 online runner(s)" in r.stderr, (
        f"an online carrier is coverage, and an offline non-carrier is not a candidate: {r.stderr}"
    )
    assert "1 runner(s) in the pool are not `online`, 0 of them carrying ubuntu-24.04" in r.stderr, (
        r.stderr
    )


def test_label_coverage_never_widens_a_class_numerator_to_foreign_arch_carriers(tmp_path: Path):
    """⛔ AN EMPTY SUB-POOL IS THE INCIDENT — WIDENING THE NUMERATOR TO THE WHOLE POOL HIDES IT.

    The class denominator (`nx64` for a bare `ubuntu-<version>`, `narm` for an `-arm` spelling) can
    legitimately be 0, and the read used to widen BOTH halves in that case
    (`if (denom == 0) { denom = pool_online; num = n }`). `n` counts EVERY online carrier, so the
    widening put foreign-arch carriers back into the numerator the class exists to exclude — and
    the verdict got BETTER as more of them were added, which is the fail-open direction:

      0 online x64 + 5 online arm64 wrongly carrying `ubuntu-24.04`
        -> `ubuntu-24.04 = 5 of 5 online runner(s)` and exit 0   (full coverage, stated)
        -> `0 of 0 ... answer it` + `⛔ UNCOVERED` + exit 5        (the incident, after the fix)

    The same shape hid a false architecture claim for the `-arm` class (0 online arm64, 2 online x64
    wrongly carrying `ubuntu-24.04-arm` read `2 of 2`, now `0 of 0`).

    Mutation: restore the widening, or use `n` as the numerator for a class -> the first arm below
    prints `5 of 5` and exits 0 -> RED; the second prints `2 of 2` -> RED.
    """
    repo = _repo_with_workflows(
        tmp_path / "cov-foreign", "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps: []\n"
    )

    # ── the bare class: every online carrier is FOREIGN-arch, the one real x64 carrier is offline ──
    foreign = _stub_gh(
        tmp_path / "gh-foreign",
        "\n".join(
            [
                f"a{i}\tonline\tself-hosted,Linux,ARM64,self-hosted-arm64,ubuntu-24.04"
                for i in range(1, 6)
            ]
            + ["x1\toffline\tself-hosted,Linux,X64,self-hosted-x64,ubuntu-24.04"]
        ),
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{foreign}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=repo,
    )
    assert r.returncode == 5, (
        f"0 online x64 runners is NO answer for a bare x64 pin however many arm64 runners wrongly "
        f"carry it — a verdict, not a green: {(r.returncode, r.stderr)}"
    )
    assert "5 of 5" not in r.stderr, (
        f"five foreign-arch carriers are not five answers; counting them makes the read WORSE as "
        f"unusable runners are added: {r.stderr}"
    )
    assert "0 of 0 online self-hosted runner(s) answer it" in r.stderr, (
        f"the denominator counts the runners that COULD answer (the online x64 pool, here empty), "
        f"and the numerator must be counted in that same population: {r.stderr}"
    )
    assert "⛔ UNCOVERED" in r.stderr, r.stderr
    assert "1 runner(s) in the pool are not `online`, 1 of them carrying ubuntu-24.04" in r.stderr, (
        f"the offline x64 carrier is still printed as CONTEXT, so the measurement stays readable: "
        f"{r.stderr}"
    )

    # ── the `-arm` class: 0 online arm64, 2 online x64 wrongly carrying the ARM spelling ─────────
    arm_repo = _repo_with_workflows(
        tmp_path / "cov-foreign-arm", "jobs:\n  a:\n    runs-on: ubuntu-24.04-arm\n    steps: []\n"
    )
    wrong_arch = _stub_gh(
        tmp_path / "gh-wrong-arch",
        "\n".join(
            f"x{i}\tonline\tself-hosted,Linux,X64,self-hosted-x64,ubuntu-24.04-arm"
            for i in range(1, 3)
        ),
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{wrong_arch}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=arm_repo,
    )
    assert "2 of 2" not in r.stderr, (
        f"an x64 runner carrying an `-arm` spelling is a false architecture claim, never coverage: "
        f"{r.stderr}"
    )
    assert "0 of 0 online self-hosted runner(s) answer it" in r.stderr, r.stderr
    assert r.returncode == 0, (
        f"an `-arm` spelling is not this pool's class on an x64 box, so it is a REPORT, not a "
        f"block: {(r.returncode, r.stderr)}"
    )


def test_label_coverage_reports_partial_coverage_rather_than_green(tmp_path: Path):
    """`0 < n < pool_total` is the erosion state: a label half the pool cannot answer is WARNED.

    The scheduled autoscaler ADDS runners, and its FILL leg registers them through
    `install-ci-runner-x64.sh` — which attaches `ubuntu-24.04` only under `CI_RUNNER_OS_LABEL`. A
    pool that drifts to `ubuntu-24.04 = 3` still printed a clean "covered" line, so the label could
    reach zero answers one fill at a time with this instrument green at every step and the return of
    the ALL-PR-BLOCKED state landing with no red in between.

    Mutation: `elif [ "$n" -lt "$pool_total" ]` -> `elif false` -> "PARTIAL" absent -> RED.
    """
    bindir = _stub_gh(tmp_path / "gh", "r1\tself-hosted-x64,ubuntu-latest\nr2\tself-hosted-x64")
    repo = _repo_with_workflows(tmp_path, "jobs:\n  a:\n    runs-on: ubuntu-latest\n    steps: []\n")
    r = _run("--status", env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}"), cwd=repo)
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert "ubuntu-latest = 1 of 2 online runner(s)" in r.stderr, r.stderr
    assert "PARTIAL" in r.stderr, (
        f"a label only half the pool answers must not read as plain coverage: {r.stderr}"
    )
    # ⛔ AND THE REMEDY IS CLASS-CORRECT, because one message for all classes prescribed a fix that
    # cannot apply. `ubuntu-latest` is the GATE's label: `scripts/ci_runner_gate.sh` attaches and
    # detaches it, and this installer never registers it — so telling an operator to "re-apply with
    # CI_RUNNER_OS_LABEL=on --repair-labels" during a fallback transition sends them to a command
    # that does not change this label at all. Only the bare `ubuntu-<version>` pin is re-applied by
    # this script, so only that class may carry the instruction.
    assert "nothing to re-apply here" in r.stderr, (
        f"a gate-owned label must not be given this script's re-apply instruction: {r.stderr}"
    )
    assert "CI_RUNNER_OS_LABEL=on --repair-labels" not in r.stderr, (
        f"the repair instruction cannot apply to a label the gate owns: {r.stderr}"
    )

    # CONTROL — the bare pin, half-covered, is the class where the instruction IS correct (a fill or
    # re-registration that omitted it is exactly what erodes coverage).
    half = _stub_gh(tmp_path / "gh-half", "x1\tself-hosted-x64,ubuntu-24.04\nx2\tself-hosted-x64")
    pin = _repo_with_workflows(
        tmp_path / "pin", "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps: []\n"
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{half}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=pin,
    )
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert "ubuntu-24.04 = 1 of 2 online runner(s)" in r.stderr, r.stderr
    assert "CI_RUNNER_OS_LABEL=on --repair-labels" in r.stderr, (
        f"a half-covered bare pin IS this script's to re-apply: {r.stderr}"
    )

    # ⛔ AND THE SAME ARM WITH THE FLAG OFF MUST NOT INVERT THE REMEDY — the fix for finding 1's (b),
    # and the destructive half. This branch is reached only when `0 < n < denom`, i.e. it has just
    # MEASURED runners carrying the label. A runner's labels are explicitly assigned (GitHub REST:
    # `Add custom labels` / `Set custom labels` / `Remove all custom labels`; registration labels
    # come from `config.sh --labels`), so a carrier is proof the pool WAS asked — "this pool is not
    # asked to serve it" was asserted on a line reporting carriers, and the remedy it printed
    # (`--repair-labels` with the variable UNSET) PUTs a WHOLE set: following it removes the label
    # from the LAST carriers and lands the pool at `0 of 12`, which the zero arm then reports as
    # intentional. Both readings must be stated and the destructive command refused.
    r = _run("--status", env=_env(tmp_path, PATH=f"{half}:{os.environ['PATH']}"), cwd=pin)
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert "CI_RUNNER_OS_LABEL=on --repair-labels" not in r.stderr, (
        f"the remedy must not re-apply a departure the operator has switched off: {r.stderr}"
    )
    # ⛔ BOTH READINGS MUST BE STATED, and this assertion used to name a string the script never
    # emits (`"leftover from a previous state"` — `grep` finds it nowhere), so it could not fail and
    # the "Mutation ... both RED" note above rested on the two assertions below it alone. Pin the
    # text the code ACTUALLY prints, positively: the both-readings sentence is the fix, a
    # single-reading revert drops one half of it, and the pin reds.
    assert "leftover from an earlier" in r.stderr, (
        f"the flag-off PARTIAL arm must name the leftover reading it fits: {r.stderr}"
    )
    assert "erosion while the pool is still asked" in r.stderr, (
        f"and the OTHER reading it fits — a single-reading message is the destructive half: {r.stderr}"
    )
    assert "proof the pool WAS asked" in r.stderr, (
        f"a carrier must outvote a shell variable, and the line must say so: {r.stderr}"
    )
    assert "Do NOT settle it by accident" in r.stderr, (
        f"the destructive instruction must be refused out loud, not printed as the fix: {r.stderr}"
    )

    # ⛔ AND THE NUMERATOR IS COUNTED IN THE SAME POPULATION AS THE DENOMINATOR — the arm that
    # reads EROSION was defeated by its own arithmetic. The denominator was fixed to the sub-pool
    # (the ARM64 runners must never claim the bare `ubuntu-<version>`), but the numerator still
    # counted EVERY carrier in the pool — including the arm64 runners whose answer the denominator
    # deliberately does not count. Measured pre-fix on this exact fixture: `ubuntu-24.04 = 8 of 7
    # runner(s)` with NO `⚠️ PARTIAL` and exit 0, because `n < denom` is false once `denom - n_real`
    # foreign carriers exist. So the one read that sees the x64 sub-pool eroding before its last
    # carrier goes printed a clean row — a ratio that cannot be true, reported as coverage — and the
    # scheduled autoscaler could walk that sub-pool to zero with this instrument green at every
    # step. The arm64 carrier is not "coverage" on the instrument's own terms either: per the
    # published label→arch mapping a bare `ubuntu-<version>` IS the x64 image, so an arm64 runner
    # answering it is the false architecture claim `_preserve_labels` now drops on re-registration.
    # Mutation: count `hit` for the whole pool (use `n` as the numerator) -> `8 of 7`, no PARTIAL,
    # and the two assertions below are RED.
    foreign = _stub_gh(
        tmp_path / "gh-foreign",
        "b1\tself-hosted-x64,ubuntu-24.04\n"
        "b2\tself-hosted-x64,ubuntu-24.04\n"
        "b3\tself-hosted-x64,ubuntu-24.04\n"
        "b4\tself-hosted-x64\n"
        "b5\tself-hosted-x64\n"
        "b6\tself-hosted-x64\n"
        "b7\tself-hosted-x64\n"
        "a1\tself-hosted-arm64,ubuntu-24.04\n"
        "a2\tself-hosted-arm64,ubuntu-24.04\n"
        "a3\tself-hosted-arm64,ubuntu-24.04\n"
        "a4\tself-hosted-arm64,ubuntu-24.04\n"
        "a5\tself-hosted-arm64,ubuntu-24.04",
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{foreign}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=pin,
    )
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert "ubuntu-24.04 = 3 of 7 online runner(s)" in r.stderr, (
        "a foreign-arch carrier must not be counted as an answer for the x64 sub-pool "
        f"(pre-fix this printed `8 of 7`): {r.stderr}"
    )
    assert "PARTIAL" in r.stderr, (
        f"4 of the 7 runners that must answer the bare pin cannot, so a clean row is a fail-open: {r.stderr}"
    )
    assert "8 of 7" not in r.stderr, (
        f"a ratio above 1 means the numerator and denominator came from different populations: {r.stderr}"
    )

    # ⛔ AND THE MIRROR: `ubuntu-latest` with NO carrier is the HEALTHY state, not a block. The gate
    # detaches that label from the pool whenever GitHub-hosted is healthy, so a zero-answer
    # `ubuntu-latest` verdict would make `--status` — and any `--status && …` guard — permanently red
    # in normal operation: the false red this instrument must never produce. The denominator is the
    # runners that COULD answer (x64 pool for a bare version label), so a two-arch pool is not read
    # as erosion either.
    healthy = _stub_gh(tmp_path / "gh2", "x1\tself-hosted,Linux,X64,self-hosted-x64,ubuntu-24.04")
    repo2 = _repo_with_workflows(
        tmp_path / "h", "jobs:\n  a:\n    runs-on: ubuntu-latest\n    steps: []\n"
    )
    r = _run("--status", env=_env(tmp_path, PATH=f"{healthy}:{os.environ['PATH']}"), cwd=repo2)
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert "report, not a block" in r.stderr, r.stderr


def test_label_coverage_does_not_verdict_a_custom_label_that_starts_ubuntu_digits(tmp_path: Path):
    """A CUSTOM label is not the bare-version class — in the verdict OR the denominator.

    The block held TWO definitions of "a bare `ubuntu-<version>` pin" eight lines apart: the
    denominator matched `^ubuntu-[0-9][0-9.]*$` (so `ubuntu-2204-tools` was an ordinary custom
    label counted against the whole pool) while the verdict arm used the `case` glob
    `ubuntu-[0-9]*`, which matches anything after the digits. A zero-carrier custom label therefore
    exited `5` and was told *"python-ci-gate is never dispatched and every PR stays BLOCKED"* — a
    false red, and a false all-PRs-blocked claim, from the one instrument whose own comment says it
    must never produce one. `tools/runner_autoscale.py:330-333` states the boundary the verdict arm
    was missing ("a custom label that merely starts `ubuntu-<digits>` … is NOT in the class"), so
    the two files disagreed about it.

    Mutation: `case "$label" in ubuntu-[0-9]*)` -> this case exits 5 and names the gate -> RED.
    Control: the bare pin in the same shape still exits 5, so the fix is not "never verdict".
    """
    pool = _stub_gh(tmp_path / "gh", "x1\tself-hosted,Linux,X64,self-hosted-x64,ubuntu-latest")
    custom = _repo_with_workflows(
        tmp_path / "custom", "jobs:\n  a:\n    runs-on: ubuntu-2204-tools\n    steps: []\n"
    )
    r = _run("--status", env=_env(tmp_path, PATH=f"{pool}:{os.environ['PATH']}"), cwd=custom)
    assert r.returncode == 0, (
        f"a custom label with no carrier is a report, not the incident state: {r.stderr}"
    )
    # The denominator is the WHOLE pool for a custom label (not the x64 sub-pool), so the two
    # arms of the block agreeing is visible in the printed line.
    assert "ubuntu-2204-tools = 0 of 1 online self-hosted runner(s)" in r.stderr, r.stderr
    assert "every PR stays BLOCKED" not in r.stderr, (
        f"a custom label must not be told it blocks every PR: {r.stderr}"
    )
    assert "⛔ UNCOVERED" not in r.stderr, r.stderr

    # CONTROL — the class the verdict exists for. Same pool, same shape, bare pin at zero — with the
    # pool ASKED to serve it (`CI_RUNNER_OS_LABEL=on`); with the flag off the same fixture is a
    # report, because a zero answer cannot be told apart from the pin applied correctly.
    bare = _repo_with_workflows(
        tmp_path / "bare", "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps: []\n"
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{pool}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=bare,
    )
    assert r.returncode == 5, (r.returncode, r.stderr)
    assert "every PR BLOCKED" in r.stderr, r.stderr


# ── 3a-bis. the intent is PER LABEL, not per block ─────────────────────────────────────────
def test_label_coverage_verdicts_only_the_label_this_script_can_register(tmp_path: Path):
    """A bare pin the installer CANNOT emit must never be verdicted, whatever the flag says.

    `resolve_os_label` can only ever set `$OS_LABEL` (`ubuntu-24.04`), but the awk's `bare` class is
    ANY `^ubuntu-[0-9][0-9.]*$`. One intent flag was therefore applied to the whole class: with
    `CI_RUNNER_OS_LABEL=on`, a workflow pinning `ubuntu-22.04` at zero took the verdict arm, exited
    `5`, and printed the remedy `CI_RUNNER_OS_LABEL=on --repair-labels` — a command that CANNOT
    apply `ubuntu-22.04`, because the installer only ever emits `$OS_LABEL`. That is a permanent red
    with an unactionable remedy: the false-red class this block refuses to create, and the mirror of
    `tools/runner_autoscale.py:330-333` ("a custom label that merely starts `ubuntu-<digits>` … is
    NOT in the class") in the other direction.

    Mutation: `if [ "$shell_asks_os_label" = 1 ]` without the `$label = $OS_LABEL` conjunct -> this
    case exits 5 -> RED.
    Control: the SAME pool and flag with `ubuntu-24.04` still exits 5, so the fix is not "the flag
    stopped working".
    """
    pool = _stub_gh(tmp_path / "gh", "x1\tself-hosted-x64,ubuntu-24.04")
    empty = _stub_gh(tmp_path / "gh-empty", "x1\tself-hosted-x64,ubuntu-latest")
    other = _repo_with_workflows(
        tmp_path / "other", "jobs:\n  a:\n    runs-on: ubuntu-22.04\n    steps: []\n"
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{pool}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=other,
    )
    assert r.returncode == 0, (
        f"a bare pin this script cannot register is a report, never a permanent red with a remedy "
        f"that cannot apply: {r.returncode} {r.stderr}"
    )
    assert "ubuntu-22.04 = 0 of 1 online self-hosted runner(s)" in r.stderr, r.stderr
    assert "nothing here re-applies ubuntu-22.04" in r.stderr, r.stderr
    assert "every PR BLOCKED" not in r.stderr, (
        f"a label this pool cannot be asked to serve must not be told it blocks every PR: {r.stderr}"
    )
    assert "--repair-labels" not in r.stderr, (
        f"the unactionable remedy must not be printed either: {r.stderr}"
    )

    # CONTROL — the label the flag actually governs, same flag, a pool with no carrier for it.
    ours = _repo_with_workflows(
        tmp_path / "ours", "jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps: []\n"
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{empty}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=ours,
    )
    assert r.returncode == 5, (r.returncode, r.stderr)
    assert "every PR BLOCKED" in r.stderr, r.stderr


# ── 3b. every DOCUMENTED `runs-on` form must be read, or refused ────────────────────────────
def test_label_coverage_reads_every_documented_runs_on_form(tmp_path: Path):
    """A required label in ANY documented `runs-on` spelling must be counted — or refused, never cleared.

    GitHub documents `runs-on` as a single string, an **array of strings**, a variable, and a
    `key: value` pair using the `group` or `labels` keys. The extractor this replaces required the
    value on the SAME line and unquoted DOUBLE quotes only, so three of those four forms were
    cleared to `exit 0` on the incident state itself:

    * `runs-on: ['ubuntu-24.04']` kept its single quotes, matched no class arm, fell to the `*)`
      report arm ("not a label this pool serves") and left `uncovered=0`;
    * a BLOCK sequence and a `group:`/`labels:` mapping yielded NOTHING at all, so the label was
      never counted and the read looked covered.

    Each fixture carries a second, COVERED label on purpose: that makes the read PARTIAL, which is
    the shape neither exit-4 arm could see (the read was not empty, so `labels_seen` never hit 0).

    Mutation (measured against the pre-fix script): restore the three-grep pipeline -> the four
    spellings below exit 0 instead of 5 -> RED.
    """
    # The pool answers `ubuntu-latest` and nothing else: the required pin has NO self-hosted answer.
    bindir = _stub_gh(tmp_path / "gh", "r1\tself-hosted-x64,ubuntu-latest")
    forms = {
        "block sequence": (
            "jobs:\n  a:\n    runs-on:\n      - self-hosted-x64\n      - ubuntu-24.04\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        "single-quoted flow sequence": (
            "jobs:\n  a:\n    runs-on: ['ubuntu-24.04']\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        "labels: mapping, block list": (
            "jobs:\n  a:\n    runs-on:\n      group: pool\n      labels:\n        - ubuntu-24.04\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        "labels: mapping, inline flow": (
            "jobs:\n  a:\n    runs-on: {group: pool, labels: [ubuntu-24.04]}\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
    }
    for i, (name, body) in enumerate(forms.items()):
        repo = _repo_with_workflows(tmp_path / f"form{i}", body)
        r = _run(
            "--status",
            env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
            cwd=repo,
        )
        assert r.returncode == 5, (
            f"{name}: a required label written this way has NO self-hosted answer, so this is the "
            f"incident state and must exit 5, not {r.returncode}: {r.stderr}"
        )
        assert "ubuntu-24.04 = 0 of 1 online self-hosted runner(s)" in r.stderr, f"{name}: {r.stderr}"
        assert "every PR BLOCKED" in r.stderr, f"{name}: {r.stderr}"

    # ⛔ AND A SPELLING NOBODY PARSED IS `exit 4`, NOT `0`. A matrix expression has no static label
    # set to verdict, so the honest answer is "no verdict" — the fail-closed direction every other
    # arm of this block already chose. The covered `ubuntu-latest` here is what makes this a PARTIAL
    # read: without the backstop it would sail through as coverage.
    expr = _repo_with_workflows(
        tmp_path / "expr",
        "jobs:\n  a:\n    runs-on: ${{ matrix.os }}\n"
        "  b:\n    runs-on: ubuntu-latest\n    steps: []\n",
    )
    r = _run("--status", env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}"), cwd=expr)
    assert r.returncode == 4, (
        f"a `runs-on` whose labels are not a static label set must refuse, not clear: {r.stderr}"
    )
    assert "STATIC label set" in r.stderr, r.stderr

    # CONTROL — `group:` alone names a runner GROUP, not a label: it must be consumed, never counted
    # (counting `pool` would print a false UNCOVERED for a "label" no runner is supposed to carry).
    grp = _repo_with_workflows(
        tmp_path / "grp",
        "jobs:\n  a:\n    runs-on:\n      group: pool\n"
        "  b:\n    runs-on: ubuntu-latest\n    steps: []\n",
    )
    r = _run("--status", env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}"), cwd=grp)
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert "pool" not in r.stderr, f"a runner GROUP was counted as a label: {r.stderr}"


# ── 3b-ii. ONE UNREADABLE MEMBER REFUSES THE BLOCK ────────────────────────────────────────
def test_label_coverage_refuses_a_block_with_any_unreadable_member(tmp_path: Path):
    r"""A parseable sibling must NOT absorb an unparsed member — the block has no static label set.

    The extractor dropped an unreadable member silently (`if (v ~ /^\$/) return`, no marker) and the
    only marker that reached the `exit 4` arm was printed when the block yielded NOTHING. So a
    `runs-on:` cleared as long as ANY part of it parsed:

    * `group: pool` + `labels: ${{ … }}` — no label emitted, and the `group:` suppressed the marker
      (`got == 0 && !pgroup`), so the block vanished entirely;
    * `runs-on: [self-hosted, "${{ matrix.arch }}"]` — `self-hosted` emitted, the expression member
      dropped, so the block read as covered.

    Both are DOCUMENTED shapes (GitHub's own example of the combined form is `group: ubuntu-runners`
    / `labels: ubuntu-24.04-16core`, and a matrix-ified workflow's first move is to put the OS into
    the label list), so this is not an exotic spelling: it is the ordinary way a required leg gets
    routed, and the instrument meant to prove coverage reported `covered` and exited 0 — clearing
    the incident state this whole block exists to surface.

    Mutation: `if (v ~ /^\$/) return` -> no `bad++` -> every fixture below exits 0/5, never 4 -> RED.
    Mutation: `finish()` back to `got == 0 && !pgroup` -> the `group:`/`labels:` fixture clears -> RED.
    Mutation: the refusal back to a PREFIX test (`/^\$/`) -> the four CONTENT fixtures below (an
    expression INSIDE a label, a YAML alias, a space-bearing scalar) are emitted as literal labels,
    no `!` is printed, and `--status` exits 0 with fabricated `= 0 of N … a report` rows -> RED.
    Mutation: drop `|| v ~ /^[>|]/` -> the two BLOCK-SCALAR fixtures below print the INDICATOR as a
    label (`⛔ >- = 0 of 1 … a report, not a block`) and exit 0 over the incident state -> RED.
    Control: a `group:` with genuinely NO `labels:` key stays a report — there is no label to check,
    which is a real read (pinned by the case above).
    """
    bindir = _stub_gh(tmp_path / "gh", "r1\tself-hosted-x64,ubuntu-latest")
    unreadable = {
        "group + expression labels": (
            "jobs:\n  a:\n    runs-on:\n      group: pool\n"
            "      labels: ${{ fromJSON(vars.labels) }}\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        "expression member in a list": (
            "jobs:\n  a:\n    runs-on: [self-hosted, \"${{ matrix.arch }}\"]\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        "group + block-list of expressions": (
            "jobs:\n  a:\n    runs-on:\n      group: pool\n      labels:\n"
            "        - ${{ matrix.os }}\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        "inline mapping with an expression": (
            "jobs:\n  a:\n    runs-on: {group: pool, labels: \"${{ matrix.os }}\"}\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        # ⛔ THE EXPRESSION **INSIDE** THE LABEL, NOT AS THE WHOLE VALUE. A prefix test (`/^\$/`)
        # emitted these as literal label names — so the block HAD a static label set, no `!` was
        # printed, and the one instrument meant to surface the all-PR-BLOCKED state exited 0. This
        # is the ordinary way a required leg gets parameterised (GitHub documents expressions in
        # `labels:`), and actionlint declines to verdict a value containing `${{` ANYWHERE
        # (`ast.go` `ContainsExpression` = `strings.Index(s, "${{")`, not a prefix test).
        "expression inside a scalar label": (
            "jobs:\n  a:\n    runs-on: ubuntu-24.04-${{ matrix.arch }}\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        "expression inside a list member": (
            "jobs:\n  a:\n    runs-on: [self-hosted-x64, \"ubuntu-24.04-${{ matrix.arch }}\"]\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        # A YAML ALIAS is a reference to a sequence elsewhere, not a label: every token here used to
        # be emitted as a label named `*pool`.
        "yaml alias": (
            "x-pool: &pool [self-hosted-x64, ubuntu-24.04]\n"
            "jobs:\n  a:\n    runs-on: *pool\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        # ⛔ WHITESPACE INSIDE A TOKEN is refused because `coverage_labels` is consumed by an
        # UNQUOTED `for label in $coverage_labels`, which word-splits — so one unreadable token
        # printed several FABRICATED labels (one row per fragment, exit 0).
        "space-bearing scalar": (
            "jobs:\n  a:\n    runs-on: self-hosted-x64 ubuntu-24.04\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        # ⛔ A BLOCK-SCALAR INDICATOR IS THE SCALAR HEADER, NOT A LABEL, AND IT PASSED THE PREDICATE.
        # `${{`, whitespace and `^[*&]` miss `>` / `|`, so the INDICATOR was printed as a label name
        # (`⛔ >- = 0 of 1 … a report, not a block`), the scalar VALUE on the next line was consumed
        # as an unreadable continuation, and the block cleared at exit 0 — over exactly the incident
        # state, with a `--status && …` guard told coverage was fine. These are ordinary YAML for a
        # single string (the folded/literal spelling of the same `ubuntu-24.04` the case above
        # refuses at exit 5), which is why the refusal cannot be a same-line-scalar assumption.
        "folded block scalar": (
            "jobs:\n  a:\n    runs-on: >-\n      ubuntu-24.04\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
        "literal block scalar": (
            "jobs:\n  a:\n    runs-on: |\n      ubuntu-24.04\n"
            "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        ),
    }
    for i, (name, body) in enumerate(unreadable.items()):
        repo = _repo_with_workflows(tmp_path / f"bad{i}", body)
        r = _run("--status", env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}"), cwd=repo)
        assert r.returncode == 4, (
            f"{name}: a block with an unreadable member has NO static label set, so it must refuse "
            f"with 4 — not clear it at {r.returncode}: {r.stderr}"
        )
        assert "STATIC label set" in r.stderr, f"{name}: {r.stderr}"

    # ⛔ AND A PARTIAL READ REFUSES **BEFORE** IT VERDICTS ANYTHING. The three exit-4 arms used to
    # sit AFTER the per-label loop and after the block-level `⛔ UNCOVERED` message, so a repo with
    # ONE unreadable `runs-on:` block AND a zero-answer `ubuntu-24.04` under `CI_RUNNER_OS_LABEL=on`
    # printed the full UNCOVERED verdict plus its `--repair-labels` remedy and THEN exited 4: the
    # exit code disowning the verdict it had just printed (the EXIT header and the runbook define `4`
    # as "NO verdict" — `docs/ops/ci-runner-x64.md`, Exit codes), and the printed remedy unable to
    # fix the actual cause, since relabelling runners cannot parse an unreadable block. That is the
    # "a red whose printed remedy cannot work is a false red" rule this block applies to
    # `ubuntu-22.04` and to the gate-owned `ubuntu-latest`. The `b:` job below is a COVERED sibling
    # that gives the loop a verdict to print; `c:` is the zero-answer bare pin (stub pool carries
    # `self-hosted-x64,ubuntu-latest`, never `ubuntu-24.04`) that made the verdict fire.
    #
    # Mutation: move the three exit-4 arms back below the loop -> `UNCOVERED` reappears in stderr at
    # rc 4 -> RED.
    partial = (
        "jobs:\n  a:\n    runs-on: ${{ matrix.os }}\n"
        "  b:\n    runs-on: ubuntu-latest\n    steps: []\n"
        "  c:\n    runs-on: ubuntu-24.04\n    steps: []\n"
    )
    repo = _repo_with_workflows(tmp_path / "partial-and-unreadable", partial)
    r = _run(
        "--status",
        env=_env(
            tmp_path,
            PATH=f"{bindir}:{os.environ['PATH']}",
            CI_RUNNER_OS_LABEL="on",
        ),
        cwd=repo,
    )
    assert r.returncode == 4, (
        "an unreadable block means NO verdict — the pool's coverage of the readable labels is not "
        f"a verdict either, so this must be 4, not {r.returncode}: {r.stderr}"
    )
    assert "STATIC label set" in r.stderr, r.stderr
    assert "UNCOVERED" not in r.stderr, (
        "the block printed the ⛔ UNCOVERED verdict and its `--repair-labels` remedy and THEN "
        "refused with 4 — the exit code disowns the verdict just printed, and the printed remedy "
        "cannot fix an unreadable block. The no-verdict arms must run BEFORE the per-label loop: "
        f"{r.stderr}"
    )
    assert "ubuntu-24.04 = 0 of" not in r.stderr, (
        f"a partial read must not verdict any label, but a per-label verdict line was printed: {r.stderr}"
    )

    # ⛔ AND THE FABRICATION ITSELF MUST BE GONE, not merely out-voted. The content fixtures above
    # prove the refusal; this proves WHY it matters — the exit-4 arm is what stands between an
    # unreadable token and the unquoted `for label in $coverage_labels`, which word-splits. Measured
    # on the pre-fix program, one `[self-hosted-x64, "ubuntu-24.04-${{ matrix.arch }}"]` printed
    # THREE fabricated rows (`ubuntu-24.04-${{`, `matrix.arch`, `}}`) as "custom labels, a report,
    # not a block" and exited 0 — with `CI_RUNNER_OS_LABEL=on`, since no fragment matches the pin.
    fabricated = _repo_with_workflows(
        tmp_path / "fabricated",
        "jobs:\n  a:\n    runs-on: [self-hosted-x64, \"ubuntu-24.04-${{ matrix.arch }}\"]\n"
        "  b:\n    runs-on: ubuntu-latest\n    steps: []\n",
    )
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
        cwd=fabricated,
    )
    assert r.returncode == 4, (
        "a `runs-on` whose label set is not static has NO verdict — the pool's coverage of the "
        f"labels it could read is not a verdict either, so this must be 4, not {r.returncode}: {r.stderr}"
    )
    combined = r.stdout + r.stderr
    assert "${{" not in combined, (
        f"an expression reached the output as if it were a label name: {combined}"
    )
    assert not re.search(r"= \d+ of \d+", combined), (
        "a per-label `= N of M` row was printed for a block with no static label set — that is the "
        f"fabrication the unquoted `for label in $coverage_labels` produces: {combined}"
    )


def test_label_coverage_reads_the_runs_on_key_in_every_yaml_spelling(tmp_path: Path):
    """A QUOTED `runs-on` KEY is the same key, so it must be MEASURED — and the form still unread is refused.

    The extractor opened a block on ONE spelling of the key (`^runs-on[ \\t]*:`), so a key written as
    a quoted scalar opened no block: `finish()` never ran, NO `!` was printed, `runs_on_unreadable`
    stayed 0, and the two "no verdict" arms could not fire (a readable sibling label always exists)
    — so a workflow whose only `ubuntu-24.04` pin was `'runs-on': ubuntu-24.04` reported that label
    NOWHERE, printed the other labels as covered, and exited 0. That is the all-PR-BLOCKED incident
    reported as covered, in the direction this block forbids, and it is the spelling a
    machine-formatted / `yq`-style workflow produces. YAML gives a plain, a single-quoted, a
    double-quoted and an explicit key the SAME mapping key (measured with PyYAML: all four resolve
    to `runs-on`, value included), so GitHub routes the job identically and the instrument may not
    see them differently. The explicit-key form is instead COUNTED against the blocks opened, so a
    spelling this pass still cannot carry refuses at 4 rather than clearing everything.

    Mutation: restore `if (line ~ /^runs-on[ \\t]*:/)` -> both quoted cases exit 0 and print no
    `ubuntu-24.04` row -> RED. Mutation: drop the `keyseen`/`opened` count -> the explicit-key case
    exits 0 -> RED.
    """
    bindir = _stub_gh(tmp_path / "gh", "r1\tself-hosted-x64,ubuntu-latest")
    quoted = {
        "single-quoted key": "jobs:\n  a:\n    'runs-on': ubuntu-24.04\n  b:\n    runs-on: ubuntu-latest\n    steps: []\n",
        "double-quoted key": 'jobs:\n  a:\n    "runs-on": ubuntu-24.04\n  b:\n    runs-on: ubuntu-latest\n    steps: []\n',
    }
    for i, (name, body) in enumerate(quoted.items()):
        repo = _repo_with_workflows(tmp_path / f"quoted{i}", body)
        r = _run(
            "--status",
            env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
            cwd=repo,
        )
        combined = r.stdout + r.stderr
        assert r.returncode == 5, (
            f"{name}: a quoted key IS the `runs-on` key, so the pin it carries must be measured — "
            f"a zero answer the pool is asked to serve is 5, not {r.returncode}: {combined}"
        )
        assert "ubuntu-24.04 = 0 of 1" in combined, (
            f"{name}: the quoted key was never measured, so the pin is reported NOWHERE — that is "
            f"the incident state cleared at exit 0: {combined}"
        )
        assert set(re.findall(r"^\s+(?:⛔ )?(\S+) = \d+ of \d+", combined, re.MULTILINE)) == {
            "ubuntu-latest",
            "ubuntu-24.04",
        }, f"{name}: a label row was printed for something that is not a label: {combined}"
        # CONTROL — quoting must not tilt the verdict either way: the same fixture under the
        # shipped default reports both readings (asked-and-gone vs never asked) and exits 0.
        r = _run("--status", env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}"), cwd=repo)
        assert r.returncode == 0, (
            f"{name}: the flag-off reading of the pin is a report, so 0 — not {r.returncode}: {r.stderr}"
        )
        assert "ubuntu-24.04 = 0 of 1" in r.stderr and "asked and gone" in r.stderr, (
            f"{name}: the quoted key must reach the same measurement as the plain one: {r.stderr}"
        )

    # ⛔ THE FORM THE PASS STILL CANNOT CARRY IS REFUSED, NOT CLEARED. `? runs-on` / `: value` is
    # valid YAML for the same mapping (measured), so it is a required leg the tool cannot see — and
    # the count of key-shaped lines against the blocks opened turns it into the honest 4 instead of
    # a 0 that measured every OTHER label and called the set covered.
    explicit = _repo_with_workflows(
        tmp_path / "explicit",
        "jobs:\n  a:\n    ? runs-on\n    : ubuntu-24.04\n  b:\n    runs-on: ubuntu-latest\n    steps: []\n",
    )
    for flag in ("on", "off"):
        r = _run(
            "--status",
            env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL=flag),
            cwd=explicit,
        )
        combined = r.stdout + r.stderr
        assert r.returncode == 4, (
            f"an explicit-key `runs-on` opens no block, so the read is PARTIAL and has no verdict — "
            f"that is 4 under CI_RUNNER_OS_LABEL={flag}, not {r.returncode}: {combined}"
        )
        assert "STATIC label set" in combined, f"flag={flag}: {combined}"
        assert not re.search(r"= \d+ of \d+", combined), (
            f"flag={flag}: a partial read must not verdict any label: {combined}"
        )


def test_label_coverage_reads_a_quoted_labels_key_and_refuses_an_unclosed_collection(tmp_path: Path):
    r"""Three shapes were CLEARED at exit 0 while a required pin went unmeasured — all fail-open.

    They are one class: the block's own contract says "a form this pass cannot read is refused",
    and each of these read as a form it COULD read.

    1. **A quoted `labels:` key.** `mapping()` and the two block arms matched `/^labels[ \t]*:/`,
       the SPELLING, not the key node. YAML gives a plain, a single-quoted and a double-quoted key
       the same mapping key — the argument this file already makes for `runs-on` — so
       `runs-on: {group: pool, "labels": [ubuntu-24.04]}` emitted NO label, `plabels` stayed 0, and
       the `group:` beside it suppressed the one refusal marker (`finish()` prints `!` only on
       `bad > 0 || (got == 0 && (!pgroup || plabels))`). Measured: rc 0 with no `ubuntu-24.04` row
       at all. The block form `'labels': ubuntu-24.04` under a `group:` behaves identically.
    2. **An unterminated flow collection.** `flowlist()` does `sub(/\]$/, "", s)`, a silent no-op
       when the `]` is not on the line, and the caller `finish()`es the block on the same line — so
       a multi-line flow sequence (valid YAML; what a formatted workflow produces) was read as its
       opening line: `runs-on: [self-hosted,` / `ubuntu-24.04]` emitted `self-hosted`, dropped the
       pin, and exited 0. Same for a multi-line flow MAPPING.
    3. **CRLF.** `trim()` stripped `[ \t]` only, so `ubuntu-24.04\r` survived into the emitted
       label, matched no class arm, and fell to the `*)` "a report, not a block" default — the
       whole read silently became "not a label this pool serves", exit 0.

    Mutation: restore `/^labels[ \t]*:/` -> the two quoted-key cases exit 0 -> RED.
    Mutation: drop the two `bad++` arms in `value()` -> the unclosed cases exit 0 -> RED.
    Mutation: drop `sub(/\r+$/, "", s)` from `trim()` -> the CRLF case exits 0 -> RED.
    """
    bindir = _stub_gh(tmp_path / "gh", "r1\tself-hosted-x64,ubuntu-latest")

    def status(repo: Path) -> subprocess.CompletedProcess:
        return _run(
            "--status",
            env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}", CI_RUNNER_OS_LABEL="on"),
            cwd=repo,
        )

    # 1. a QUOTED `labels:` key is the same key — measured, exactly like the plain spelling.
    measured = {
        "flow mapping, double-quoted key": 'jobs:\n  a:\n    runs-on: {group: pool, "labels": [ubuntu-24.04]}\n  b:\n    runs-on: ubuntu-latest\n    steps: []\n',
        "block mapping, single-quoted key": "jobs:\n  a:\n    runs-on:\n      group: pool\n      'labels': ubuntu-24.04\n  b:\n    runs-on: ubuntu-latest\n    steps: []\n",
    }
    for i, (name, body) in enumerate(measured.items()):
        r = status(_repo_with_workflows(tmp_path / f"ql{i}", body))
        combined = r.stdout + r.stderr
        assert r.returncode == 5, (
            f"{name}: a quoted `labels:` key carries a required pin this pool is asked to serve, "
            f"so a zero answer is 5 — not {r.returncode}: {combined}"
        )
        assert "ubuntu-24.04 = 0 of 1" in combined, (
            f"{name}: the pin was never measured — the `group:` beside the quoted key suppressed "
            f"the refusal as well, which is the incident state cleared at exit 0: {combined}"
        )

    # 2. an UNCLOSED collection has no static label set, so it is 4 (no verdict) — never 0.
    unclosed = {
        "multi-line flow sequence": "jobs:\n  a:\n    runs-on: [self-hosted,\n      ubuntu-24.04]\n  b:\n    runs-on: ubuntu-latest\n    steps: []\n",
        "multi-line flow mapping": "jobs:\n  a:\n    runs-on: {group: pool,\n      labels: [ubuntu-24.04]}\n  b:\n    runs-on: ubuntu-latest\n    steps: []\n",
    }
    for i, (name, body) in enumerate(unclosed.items()):
        r = status(_repo_with_workflows(tmp_path / f"un{i}", body))
        combined = r.stdout + r.stderr
        assert r.returncode == 4, (
            f"{name}: the members past the line break cannot be read, so the read is PARTIAL and "
            f"has no verdict — that is 4, not {r.returncode}: {combined}"
        )
        assert "STATIC label set" in combined, f"{name}: {combined}"
        assert not re.search(r"= \d+ of \d+", combined), (
            f"{name}: a partial read must not verdict any label: {combined}"
        )
        # CONTROL — the identical array on ONE line is a static label set, and it verdicts.
        one_line = body.replace("[self-hosted,\n      ubuntu-24.04]", "[self-hosted, ubuntu-24.04]").replace(
            "{group: pool,\n      labels: [ubuntu-24.04]}", "{group: pool, labels: [ubuntu-24.04]}"
        )
        assert one_line != body, f"{name}: the control fixture did not change — fix the substitution"
        ctl = status(_repo_with_workflows(tmp_path / f"un{i}-ctl", one_line))
        assert ctl.returncode == 5, (
            f"{name} (control, one line): a readable static set verdicts at 5 — not {ctl.returncode}: "
            f"{ctl.stdout}{ctl.stderr}"
        )

    # 3. CRLF must not fabricate a label: `ubuntu-24.04\r` is not a class arm and is not a name.
    crlf = _repo_with_workflows(
        tmp_path / "crlf",
        "jobs:\r\n  a:\r\n    runs-on: ubuntu-24.04\r\n  b:\r\n    runs-on: ubuntu-latest\r\n    steps: []\r\n",
    )
    r = status(crlf)
    combined = r.stdout + r.stderr
    assert r.returncode == 5, (
        f"a CRLF workflow names the same labels as an LF one, so the pin's zero answer is 5 — not "
        f"{r.returncode}: {combined}"
    )
    assert "ubuntu-24.04 = 0 of 1" in combined, (
        "the `\\r` was kept in the label, so every row fell to the "
        f"\"not a label this pool serves\" default: {combined}"
    )
    assert "\r" not in combined, f"a carriage return survived into the report: {combined!r}"


# ── 4. dry run = plan only ──────────────────────────────────────────────────────────────────
def test_dry_run_decides_nothing_and_calls_nothing(tmp_path: Path):
    """A plan is the operator's step: no token, no download, no registration, no label read."""
    r = _run(
        "--count", "1", "--dry-run",
        env=_env(tmp_path, CI_RUNNER_NCPU="16", CI_RUNNER_ARCH="x86_64"),
    )
    out = r.stdout + r.stderr
    assert r.returncode == 0, f"a hermetic dry run must succeed: {r.stderr}"
    assert "dry-run: would" in out, out
    for forbidden in ("registration-token", "remove-token", "downloading", "sha256 verified"):
        assert forbidden not in out, f"a dry run reached {forbidden!r}: {out}"


# ── 5. COUNT is validated for every mode ────────────────────────────────────────────────────
def test_count_is_validated_for_every_mode_not_just_install(tmp_path: Path):
    """`--count 0 --uninstall` must not exit 0 having deregistered nothing."""
    for args in (
        ("--count", "0", "--uninstall", "--dry-run"),
        ("--count", "0", "--status"),
        ("--count", "0", "--repair-labels"),
        ("--count", "abc", "--uninstall", "--dry-run"),
        ("--count", "-2", "--uninstall", "--dry-run"),
    ):
        r = _run(*args, env=_env(tmp_path))
        assert r.returncode == 1, f"{args} must be a usage error, got {r.returncode}: {r.stderr}"
        assert "REFUSED" in r.stderr and "--count" in r.stderr, r.stderr
        # and it must not have got as far as acting on anything
        assert "skip:" not in r.stderr and "deregistered" not in r.stderr, r.stderr


# ── 5b. `--uninstall` deletes only what is provably a runner install ─────────────────────
def _stub_tool(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    p = bin_dir / name
    p.write_text(f"#!/usr/bin/env bash\n{body}\n")
    p.chmod(0o755)


#: GNU `install`'s `-D` (create the destination's parents) has no BSD equivalent, and BSD/macOS
#: `install` rejects the call outright. The installer writes its drop-in with `install -D`, so on a
#: dev box EVERY install-mode arm reded at "cannot install the unit drop-in (is sudo available?)" —
#: a HOST limitation reported as a product failure, pointing at a `sudo` that is fine. This shim is
#: installed ONLY where the real tool cannot do what the product asks, so a Linux CI box still runs
#: the real `install` (see `_gnu_install`).
_INSTALL_D_SHIM = """
# emulates GNU `install -D -m MODE SRC DST` where the host's install has no -D
mode=0644; src=; dst=
while [ $# -gt 0 ]; do
  case "$1" in
    -D) shift ;;
    -m) mode="$2"; shift 2 ;;
    *)  if [ -z "$src" ]; then src="$1"; else dst="$1"; fi; shift ;;
  esac
done
[ -n "$dst" ] || exit 2
mkdir -p "$(dirname "$dst")" && cp "$src" "$dst" && chmod "$mode" "$dst"
"""


def _gnu_install() -> bool:
    """Does THIS host's `install` implement GNU's `-D`? A `--version` read, not a guess."""
    tool = shutil.which("install")
    if not tool:
        return False
    try:
        out = subprocess.run([tool, "--version"], capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - a broken host tool
        return False
    return "GNU" in (out.stdout + out.stderr)


def _uninstall_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    """An uninstall env with `sudo`/`gh` stubs, a pinned arch, and a hermetic unit directory.

    ⛔ `CI_RUNNER_UNIT_DIR` IS NOT OPTIONAL HERE. Unpinned, the installer stats the REAL
    `/etc/systemd/system` for `actions.runner.daniel-ospina-tortoise.pi-runner-x64-1.service` — the
    unit this PR's own `svc.sh install` writes — so on the box these runners live on every
    uninstall arm that expects a removal gets `rc=3` with the directory intact (measured in review:
    arm A unpinned `rc=3`, dir survives; arm B pinned `rc=0`, dir gone). A test may not depend on
    whose host it runs on.

    The `sudo` stub logs its argv and then EXECUTES it, so `sudo rm -rf` really removes the
    directory — a no-op stub would make every removal arm vacuous.
    """
    bin_dir = tmp_path / "bin"
    _stub_tool(bin_dir, "sudo", f'printf "%s\\n" "$*" >> {tmp_path / "sudo.log"}\nexec "$@"')
    _stub_tool(bin_dir, "gh", 'echo "tok"')
    unit_dir = tmp_path / "systemd"
    unit_dir.mkdir(exist_ok=True)
    env = _env(tmp_path / "base", PATH=f"{bin_dir}:{os.environ['PATH']}", CI_RUNNER_ARCH="x86_64")
    env.update({"CI_RUNNER_UNIT_DIR": str(unit_dir)})
    env.update(extra)
    return env


def _deregisterable(runner: Path) -> Path:
    """A configured runner install whose `config.sh remove` SUCCEEDS (rc=0, like the real thing).

    ⛔ `config.sh` IS PART OF THE FIXTURE, and its absence is why the uninstall "positive arms"
    used to be vacuous: with no `config.sh` in the directory, `./config.sh remove` could only FAIL,
    and the pre-fix script deleted the directory and exited 0 anyway — so each arm exercised the
    failure path while asserting a successful removal. The stub exits 0 exactly as a real
    `config.sh remove` does against a registered runner, so the arm now reaches the path it names.
    The refused arm is pinned separately in
    `test_a_failed_deregistration_leaves_the_directory_and_exits_3`.
    """
    runner.mkdir(parents=True, exist_ok=True)
    (runner / ".runner").write_text("{}\n")
    _stub_tool(runner, "config.sh", "exit 0")
    return runner


def test_uninstall_refuses_to_sudo_rm_a_directory_that_is_not_a_runner(tmp_path: Path):
    """`CI_RUNNER_BASE` is operator input; "a directory exists" is not proof of a runner.

    The pre-fix gate was `[ -d "$d" ]` followed by `sudo rm -rf "$d"`, so
    `CI_RUNNER_BASE=/opt --uninstall` (or `$HOME/work`) recursively deleted whatever was there.
    Non-vacuity, measured on the pre-fix script: the unrelated directory below was DELETED and
    the run exited 0; post-fix it exits 2 and the directory and its file survive.

    The positive arm rides in the same test so the gate cannot pass by refusing everything: an
    install-shaped directory (`.runner`) IS deregistered and removed.
    """
    calls = tmp_path / "sudo.log"
    # ⛔ `CI_RUNNER_UNIT_DIR` IS PINNED, and that pin is the difference between a hermetic test and
    # a host-dependent one. Unpinned, the installer stats the REAL `/etc/systemd/system` for
    # `actions.runner.daniel-ospina-tortoise.pi-runner-x64-1.service` — the unit this PR's own
    # `svc.sh install` writes — so on the box these runners live on the positive arm got `rc=3`
    # with the directory still on disk, i.e. a RED that no assertion here is about. `_uninstall_env`
    # also supplies the `sudo` stub (logging to `calls`) and the `gh` stub.
    env = _uninstall_env(tmp_path)

    debris = tmp_path / "not-a-runner"
    debris.mkdir()
    (debris / "important.txt").write_text("an operator's unrelated tree\n")
    r = _run("--uninstall", "--count", "1", env={**env, "CI_RUNNER_BASE": str(debris)})
    assert r.returncode == 2, f"a non-runner directory must be refused, got {r.returncode}: {r.stderr}"
    assert "not a runner install" in r.stderr, r.stderr
    assert debris.is_dir() and (debris / "important.txt").exists(), (
        "the installer deleted a directory it could not prove was a runner"
    )
    # the refusal is the same gate in a plan: it is not deferred to the destructive step
    r = _run("--uninstall", "--count", "1", "--dry-run", env={**env, "CI_RUNNER_BASE": str(debris)})
    assert r.returncode == 2 and "not a runner install" in r.stderr, r.stderr

    # ⛔ `config.sh` ALONE IS NOT PROOF, and accepting it deleted a directory this installer never
    # created. It is a very common filename, and a bare `config.sh` that exits 0 satisfies
    # `./config.sh remove …` — so the loop reached `sudo rm -rf` on an unrelated tree and reported a
    # clean removal (measured before the fix: `deregistered proj`, EXIT=0, tree gone). It also adds
    # no coverage: the tarball is extracted in ONE `tar xzf`, so `config.sh` and `bin/Runner.Listener`
    # always land together.
    cfg_only = tmp_path / "a-config-script-that-is-not-a-runner"
    cfg_only.mkdir()
    _stub_tool(cfg_only, "config.sh", "exit 0")
    r = _run("--uninstall", "--count", "1", env={**env, "CI_RUNNER_BASE": str(cfg_only)})
    assert r.returncode == 2, f"a lone config.sh is not proof of a runner: {r.returncode} {r.stderr}"
    assert "not a runner install" in r.stderr, r.stderr
    assert cfg_only.is_dir() and (cfg_only / "config.sh").exists(), (
        "the installer deleted a directory it could not prove was a runner"
    )

    # positive arm: `.runner` is proof of a configured runner, so this one IS removed
    runner = _deregisterable(tmp_path / "a-runner")
    r = _run("--uninstall", "--count", "1", env={**env, "CI_RUNNER_BASE": str(runner)})
    assert r.returncode == 0, r.stderr
    assert not runner.exists(), f"a configured runner directory must be removed: {r.stderr}"
    assert "rm -rf" in calls.read_text(), "the sudo stub never saw the delete — the arm is vacuous"

    # ⛔ AND THE OTHER HALF OF THAT GATE: an install whose DEREGISTRATION FAILED is not deleted and
    # is not reported as success. `config.sh` and `.runner` live in the directory, so deleting it is
    # what turns "still registered in the repo" into an unrecoverable state — no local record, and a
    # re-run that reports "nothing to uninstall". The exit code is the file's own contract:
    # `3 OPERATION failed — … config.sh …`, never 0.
    failed = _deregisterable(tmp_path / "a-runner-that-could-not-be-removed")
    _stub_tool(failed, "config.sh", "exit 1")
    r = _run("--uninstall", "--count", "1", env={**env, "CI_RUNNER_BASE": str(failed)})
    assert r.returncode == 3, (
        "a failed deregistration is an OPERATION failure — it must not be reported as a clean "
        f"removal: {r.returncode} {r.stderr}"
    )
    assert failed.is_dir() and (failed / ".runner").exists(), (
        "a failed deregistration deleted the directory that holds its registration — the retry "
        f"(and `--status`) now has nothing to read: {r.stderr}"
    )
    assert "could not deregister" in r.stderr and "LEFT" in r.stderr, r.stderr

    # ⛔ THE UNIT-DIR PIN IS LOAD-BEARING, so this arm must be able to see it: the SAME runner
    # directory, with its unit present in the pinned dir and no `svc.sh`, is refused with rc=3 and
    # survives. That is precisely the state the UNPINNED env reaches on a host with the unit
    # installed (the review measured `rc=3`, directory survives), so dropping the pin again turns
    # the assertion above red instead of silently depending on whose box runs it.
    unit = "actions.runner.daniel-ospina-tortoise.pi-runner-x64-1.service"
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    (unit_dir / unit).write_text("[Unit]\n")
    held = tmp_path / "a-runner-with-its-unit-installed"
    held.mkdir()
    (held / ".runner").write_text("{}\n")
    r = _run("--uninstall", "--count", "1", env={**env, "CI_RUNNER_BASE": str(held)})
    assert r.returncode == 3, (
        "a configured runner whose unit is installed and has no svc.sh must be LEFT intact at "
        f"exit 3 — this is the state an UNPINNED unit dir produces on the runners' own host, which "
        f"is why the pin above exists: {r.returncode} {r.stderr}"
    )
    assert held.is_dir(), r.stderr
    (unit_dir / unit).unlink()


# ── 5c0. a FAILED delete is an operation failure, not a clean removal ──────────────────────
def test_a_failed_delete_reports_an_operation_failure_not_a_clean_removal(tmp_path: Path):
    """`sudo rm -rf` is the last destructive step and its status used to be discarded.

    `set -e` is off on this script and `rc` was untouched, so a `sudo rm` that failed printed
    `deregistered <name>`, left the directory on disk, and exited 0 — the same fail-open shape the
    unit branch (5c) and the deregistration branch (5b) were fixed for. The registration IS gone at
    that point, so a re-run cannot deregister it either: the operator has to be told the directory
    survived, and told by the exit code as well as the prose.
    """
    env = _uninstall_env(tmp_path)
    # a `sudo` stub that fails ONLY the delete, exec'ing everything else
    _stub_tool(
        tmp_path / "bin", "sudo",
        f'printf "%s\\n" "$*" >> {tmp_path / "sudo.log"}\n'
        'case "$*" in *"rm -rf"*) exit 1 ;; esac\nexec "$@"',
    )
    runner = _deregisterable(tmp_path / "base")
    r = _run("--uninstall", "--count", "1", env={**env, "CI_RUNNER_BASE": str(runner)})
    assert r.returncode == 3, (
        "a delete that failed must not be reported as a clean removal: "
        f"{r.returncode} {r.stderr}"
    )
    assert "deregistered" in r.stderr, f"the deregistration did succeed: {r.stderr}"
    assert "could not remove" in r.stderr and "by hand" in r.stderr, r.stderr
    assert runner.is_dir() and (runner / ".runner").exists(), r.stderr


# ── 5c. a unit that cannot be removed must not be deleted out from under ─────────────────────
def test_uninstall_never_deletes_under_an_enabled_unit_it_failed_to_remove(tmp_path: Path):
    """The unit is removed FIRST; if that fails the directory and its registration are LEFT INTACT.

    Pre-fix, the destructive step was
    `[ -f ./svc.sh ] && sudo ./svc.sh stop >/dev/null 2>&1; sudo ./svc.sh uninstall >/dev/null 2>&1`
    — the `-f` guard covered `stop` only, `uninstall` ran unconditionally (where, with no svc.sh, it
    can only fail), and its exit status was discarded. `sudo rm -rf` then ran anyway and the run
    exited 0, so an enabled unit survived pointing at a deleted WorkingDirectory while
    `--uninstall` reported a clean removal. Measured on the pre-fix script: the directory was
    DELETED and the run exited 0; post-fix it exits 3 and the directory survives.
    """
    unit = "actions.runner.daniel-ospina-tortoise.pi-runner-x64-1.service"

    # arm 1: svc.sh exists but `svc.sh uninstall` fails while the unit is still installed
    env = _uninstall_env(tmp_path)
    (Path(env["CI_RUNNER_UNIT_DIR"]) / unit).write_text("[Unit]\nDescription=a runner\n")
    runner = tmp_path / "base"
    runner.mkdir()
    (runner / ".runner").write_text("{}\n")
    _stub_tool(runner, "svc.sh", "exit 1")   # `stop` and `uninstall` both fail
    r = _run("--uninstall", "--count", "1", env=env)
    assert r.returncode == 3, f"a failed unit removal is an OPERATION failure (3), got {r.returncode}: {r.stderr}"
    assert "could not remove the systemd unit" in r.stderr and unit in r.stderr, r.stderr
    assert runner.is_dir() and (runner / ".runner").exists(), (
        "the installer deleted the directory out from under a unit it could not remove"
    )
    assert "rm -rf" not in (tmp_path / "sudo.log").read_text(), "sudo rm -rf ran anyway"

    # arm 2: the unit is installed but the directory has no svc.sh, so it cannot be removed from here
    env = _uninstall_env(tmp_path / "no-svc")
    (Path(env["CI_RUNNER_UNIT_DIR"]) / unit).write_text("[Unit]\n")
    runner = tmp_path / "no-svc" / "base"
    runner.mkdir(parents=True)
    (runner / ".runner").write_text("{}\n")
    r = _run("--uninstall", "--count", "1", env=env)
    assert r.returncode == 3, r.stderr
    assert "has no svc.sh" in r.stderr and runner.is_dir(), r.stderr

    # positive control: the unit IS removable, so the directory IS deleted and nothing is warned
    env = _uninstall_env(tmp_path / "clean")
    (Path(env["CI_RUNNER_UNIT_DIR"]) / unit).write_text("[Unit]\n")
    runner = _deregisterable(tmp_path / "clean" / "base")
    _stub_tool(runner, "svc.sh", "exit 0")
    r = _run("--uninstall", "--count", "1", env=env)
    assert r.returncode == 0, r.stderr
    assert not runner.exists(), f"a removable unit's directory must be deleted: {r.stderr}"
    assert "could not remove" not in r.stderr, r.stderr


# ── 5c1. a unit that outlives its directory is never reported as "nothing to uninstall" ──────
def test_an_installed_unit_with_no_runner_directory_is_reported_not_called_clean(tmp_path: Path):
    """`--uninstall` must not exit 0 on an instance whose directory is gone but whose unit is not.

    Phase 1 skipped every instance whose DIRECTORY was absent before the unit was ever considered,
    and the block then printed `nothing to uninstall` and exited 0 — while an enabled unit kept
    restarting into a `WorkingDirectory` that no longer exists. The unit name needs no directory
    (`unit_for` derives it from the instance NUMBER), so the unit is knowable there. Without
    `$d/svc.sh` it cannot be uninstalled from this script, so it is REPORTED and the run exits 3:
    a caller must never read "ok" for a box that still runs a runner service. Measured on the
    pre-fix script: `skip: … does not exist` / `nothing to uninstall` / EXIT=0, unit still on disk.
    """
    env = _uninstall_env(tmp_path)
    unit = "actions.runner.daniel-ospina-tortoise.pi-runner-x64-1.service"
    (Path(env["CI_RUNNER_UNIT_DIR"]) / unit).write_text("[Unit]\n")
    absent = tmp_path / "nowhere"          # the directory a hand `rm -rf` (or the old gate) removed
    r = _run("--uninstall", "--count", "1", env={**env, "CI_RUNNER_BASE": str(absent)})
    assert r.returncode == 3, (
        f"an installed unit with no runner directory is an OPERATION failure: {r.returncode} {r.stderr}"
    )
    assert "nothing to uninstall" not in r.stderr, r.stderr
    assert unit in r.stderr and "systemctl disable --now" in r.stderr, r.stderr

    # …and with no unit either, the same invocation is still the clean no-op it claims to be
    clean = _uninstall_env(tmp_path / "clean")
    r = _run("--uninstall", "--count", "1", env={**clean, "CI_RUNNER_BASE": str(absent)})
    assert r.returncode == 0 and "nothing to uninstall" in r.stderr, r.stderr


# ── 5d. every removal token is minted BEFORE the first deletion ──────────────────────────────
def test_a_token_mint_failure_leaves_every_runner_untouched(tmp_path: Path):
    """A mint that fails on runner 2 must not leave runner 1 already deregistered and deleted.

    The mint used to sit inside the deleting loop, so the `die` fired after the first directory was
    gone — a half-deleted set (which an earlier comment in the installer claimed impossible). It is
    now a separate phase: on the pre-fix script the first directory was DELETED and the run exited
    3; post-fix both directories survive and the refusal says so.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    count = tmp_path / "mints"
    # succeed on the first mint, fail on the second
    _stub_tool(
        bin_dir, "gh",
        f'n=$(cat {count} 2>/dev/null || echo 0); echo $((n+1)) > {count}\n'
        f'[ "$n" -lt 1 ] && {{ echo tok; exit 0; }}; echo "gh: boom" >&2; exit 1',
    )
    _stub_tool(bin_dir, "sudo", f'printf "%s\\n" "$*" >> {tmp_path / "sudo.log"}\nexec "$@"')
    unit_dir = tmp_path / "systemd"
    unit_dir.mkdir()
    env = _env(
        tmp_path / "base", PATH=f"{bin_dir}:{os.environ['PATH']}",
        CI_RUNNER_ARCH="x86_64", CI_RUNNER_UNIT_DIR=str(unit_dir),
    )
    dirs = [tmp_path / "base", tmp_path / "base-2"]
    for d in dirs:
        d.mkdir()
        (d / ".runner").write_text("{}\n")

    r = _run("--uninstall", "--count", "2", env=env)
    assert r.returncode == 3, f"a token-mint failure is an OPERATION failure: {r.returncode} {r.stderr}"
    assert "NOTHING was deregistered or deleted" in r.stderr, r.stderr
    assert all(d.is_dir() for d in dirs), f"a half-deleted set: {[d.name for d in dirs if not d.is_dir()]}"
    sudo_log = tmp_path / "sudo.log"
    assert not sudo_log.exists() or "rm -rf" not in sudo_log.read_text(), (
        "a delete ran before every token was minted"
    )


# ── 5e. the arch refusal is an INSTALL guard, not a decommissioning gate ─────────────────────
def test_the_arch_refusal_governs_install_but_not_uninstall(tmp_path: Path):
    """A non-x86_64 host cannot INSTALL — and the arch guard does not refuse UNINSTALL.

    The guard sat ABOVE the uninstall block, so `--uninstall` on an aarch64 host (this fleet's
    Apple-Silicon box, and the five ARM64 pool runners) exited 2 and removed nothing: a runner
    could not be decommissioned from the host it was installed on, while the runbook claimed the
    refusal "still governs every INSTALL".

    ⚠️ WHAT THIS PROVES, AND WHAT IT DOES NOT. The `config.sh` below is a STUB that exits 0, so the
    final arm proves that the GUARD no longer refuses the removal on a foreign arch — NOT that a
    real deregistration succeeds there. It does not: the runner package's `config.sh remove` execs
    `./bin/Runner.Listener`, an x86-64 ELF, so on aarch64 the exec fails and the runner stays
    registered (the runbook's `--uninstall` bullet states this, and the installer surfaces the
    captured output). Testing the real failure would need either the real x64 package on the host
    or an `exec format error` stub; the stub here is deliberately the matching-arch case.

    Non-vacuity, measured on the pre-fix installer: the same `--uninstall --dry-run` exited **2**
    with "this installer is for x86_64 hosts" and planned nothing; post-fix it plans the removal
    (exit 0) and the removal itself succeeds.
    """
    env = _uninstall_env(tmp_path, CI_RUNNER_ARCH="aarch64")
    runner = tmp_path / "base"
    runner.mkdir()
    (runner / ".runner").write_text("{}\n")

    # INSTALL is still refused on the foreign arch, before any download or registration
    refused = _run(
        "--count", "1", "--dry-run",
        env=_env(tmp_path, CI_RUNNER_ARCH="aarch64", CI_RUNNER_NCPU="16"),
    )
    assert refused.returncode == 2, f"a non-x86_64 INSTALL must still be refused: {refused.stderr}"
    assert "x86_64 hosts" in refused.stderr, refused.stderr

    # the PLAN is produced (and the arch guard is not what stopped anything)
    plan = _run("--uninstall", "--count", "1", "--dry-run", env={**env, "CI_RUNNER_BASE": str(runner)})
    assert plan.returncode == 0, (
        "a non-x86_64 host must still be able to PLAN a removal — the arch refusal is an INSTALL "
        f"guard: {plan.returncode} {plan.stderr}"
    )
    assert "would stop and uninstall" in plan.stderr and "x86_64 hosts" not in plan.stderr, plan.stderr
    assert runner.is_dir(), "a dry run removed the directory"

    # …and the removal completes when the deregistration can run (the stub stands in for a
    # matching-arch `config.sh remove`; see this test's docstring for what that does NOT prove).
    _stub_tool(runner, "config.sh", "exit 0")
    done = _run("--uninstall", "--count", "1", env={**env, "CI_RUNNER_BASE": str(runner)})
    assert done.returncode == 0, f"a non-x86_64 host must be able to decommission a runner: {done.stderr}"
    assert not runner.exists(), done.stderr


# ── 6. bounds: unreadable is refused, infinite is a bound ───────────────────────────────────
def test_unreadable_bounds_are_refused_and_unlimited_forks_is_a_reading(tmp_path: Path):
    """A bound nobody can read is refused; `ulimit -u` = `unlimited` IS readable (it is infinity)."""
    unbounded = _run(
        "--count", "1", "--dry-run",
        env=_env(tmp_path, CI_RUNNER_ARCH="x86_64", CI_RUNNER_NCPU="16", CI_RUNNER_FORK_CAP="unlimited"),
    )
    assert unbounded.returncode == 0, unbounded.stderr
    assert "forks unbounded" in unbounded.stderr, (
        f"an infinite fork cap must read as no bound, not as an unreadable one: {unbounded.stderr}"
    )

    # NOTE: an EMPTY value is "unset" (`${VAR:-…}`), so it falls back to the real `ulimit -u` —
    # only a value that is present and unparseable is refused.
    for cap in ("garbage", "unknown", "12k"):
        r = _run(
            "--count", "1", "--dry-run",
            env=_env(tmp_path, CI_RUNNER_ARCH="x86_64", CI_RUNNER_NCPU="16", CI_RUNNER_FORK_CAP=cap),
        )
        assert r.returncode == 2, f"CI_RUNNER_FORK_CAP={cap!r} must be refused: {r.returncode} {r.stderr}"
        assert "cannot read the fork cap" in r.stderr, r.stderr

    # a garbage sizing override is a usage error, never silently $(( )) -> 0
    r = _run(
        "--count", "1", "--dry-run",
        env=_env(tmp_path, CI_RUNNER_ARCH="x86_64", CI_RUNNER_NCPU="16", CI_RUNNER_CORES_PER_RUNNER="two"),
    )
    assert r.returncode == 1, r.stderr
    assert "CORES_PER_RUNNER must be a non-negative integer" in r.stderr, r.stderr

    # ⛔ THE OTHER HOST READING IS A GUARD REFUSAL, NOT A USAGE ERROR — the same class as `FORK_CAP`
    # above, and the runbook says so. `CI_RUNNER_NCPU` is a seam for reading the core count, so an
    # unparseable value is refused rather than coerced to 0 (which would refuse every install on a
    # bound nobody read). Pinned here because the runbook's exit-code split (1 for the seven sizing
    # units, 2 for the two host readings) is only true while both readings behave that way.
    r = _run(
        "--count", "1", "--dry-run",
        env=_env(tmp_path, CI_RUNNER_ARCH="x86_64", CI_RUNNER_NCPU="two"),
    )
    assert r.returncode == 2, f"an unreadable core count must be refused as a guard: {r.returncode} {r.stderr}"
    assert "cannot read the core count" in r.stderr, r.stderr


# ── 7. the published exit contract ──────────────────────────────────────────────────────────
def test_exit_codes_and_help_distinguish_refusal_from_operation_failure(tmp_path: Path):
    """1 usage · 2 guard refused · 3 operation failed — and `--help` prints the whole contract."""
    usage = _run("--fallback", "sideways", "--print-labels", env=_env(tmp_path))
    assert usage.returncode == 1, usage.stderr

    # a missing tool is an OPERATION failure (3), not a guard refusal (2): the one distinction the
    # contract promises is exactly what a caller needs to decide whether re-running helps.
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    no_tools = _run("--status", env=_env(tmp_path, PATH=str(empty_bin)))
    assert no_tools.returncode == 3, f"a missing tool must exit 3, got {no_tools.returncode}: {no_tools.stderr}"
    assert "not on PATH" in no_tools.stderr, no_tools.stderr

    refused = _run("--count", "1", "--dry-run", env=_env(tmp_path, CI_RUNNER_ARCH="aarch64"))
    assert refused.returncode == 2, refused.stderr

    help_out = _run("--help", env=_env(tmp_path)).stdout
    for must in ("--uninstall", "--fallback", "--print-labels", "--repair-labels", "REBOOT", "EXIT"):
        assert must in help_out, f"--help dropped {must!r} (the help text must cover the whole header): {help_out}"


# ── 8. the runbook's line map is a MEASUREMENT, so re-measure it ─────────────────────────────
def test_the_runbooks_installer_line_map_lands_on_what_it_names():
    """The runbook's `install-ci-runner-x64.sh:NNN` map is what another operator's fixer is sent to.

    A line map records a PAST state of a file that keeps changing; two of its refs had already
    drifted (the gate's `current_mode` and the re-apply condition — corrected in the same PR), and
    every edit above them shifts the rest. So the refs are re-derived here: the map bullet is
    located by its own opening ref, every `:NNN` in it must be inside the installer, and the
    labelled refs (`forks`, `disk`, and friends) must land on the line that does the thing named.
    """
    runbook = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text()
    lines = runbook.splitlines()
    start = next((i for i, line in enumerate(lines) if "tools/install-ci-runner-x64.sh:" in line), None)
    assert start is not None, (
        "the runbook no longer cites `tools/install-ci-runner-x64.sh:<line>` — re-anchor this pin "
        "to whatever map replaced it rather than deleting it"
    )
    idx = start
    bullet: list[str] = []
    for line in lines[idx:]:
        if not line.strip():
            break
        bullet.append(line)
    map_text = "\n".join(bullet)

    installer = INSTALLER.read_text().splitlines()
    refs = {int(n) for n in re.findall(r":(\d+)(?:-\d+)?\b", map_text)}
    assert refs, f"no line refs parsed out of the map bullet: {map_text!r}"
    out_of_range = {n: len(installer) for n in refs if not 1 <= n <= len(installer)}
    assert not out_of_range, f"the runbook cites lines past EOF ({len(installer)} lines): {out_of_range}"

    # label -> a regex that must match the line the runbook points at
    anchors = {
        "forks": r"FORK HEADROOM FIRST",
        "disk": r"DISK NEXT",
        "cpu/memory": r"CPU LAST",
        "fallback_engaged": r"^fallback_engaged\(\)",
        # ⛔ THE ANCHOR THIS CHANGE ADDS. Without an entry it was checked only by the in-range arm,
        # so the next edit above it moved `resolve_os_label` and the map kept pointing at an
        # unrelated line — exactly the drift this dict's own comment records for `repair` /
        # `print-labels`, and why it demands EVERY anchor be found by name.
        "resolve_os_label": r"^resolve_os_label\(\)",
        "resolve_labels": r"^resolve_labels\(\)",
        "verify": r'\[ "\$got" = "\$SHA256_LINUX_X64" \]',
        "token": r"registration-token",
        # ⛔ THE TWO MODE BLOCKS THE MAP LINKS TO. Both were cited one whole guard-block away from
        # where they actually start after a fix commit shifted lines above them — the labelled
        # anchors below (`forks`, `verify`, …) all still landed, so nothing caught it (review
        # finding, cycle 2). A ref that points INTO a guard the sentence does not name is worse than
        # no ref: a fixer sent to `:327` edits the capacity guard on the destructive path.
        "uninstall": r'^if \[ "\$MODE" = uninstall \]',
        "install": r'^if \[ "\$MODE" = install \]',
        # The two MODE blocks that sit between the labelled anchors above. `repair` and
        # `--print-labels` were cited by NUMBER and drifted +4 the moment an edit landed above them,
        # while every anchored ref still landed — so nothing caught it (measured by a verifier that
        # re-checked the map by hand). Anchoring them is what makes that drift red instead.
        "repair": r'^if \[ "\$MODE" = repair \]',
        "print-labels": r'^if \[ "\$MODE" = labels \]',
    }
    # ⛔ THE SYSTEMD REF IS NOT IN THE DICT ABOVE BECAUSE THE MAP DOES NOT WRITE IT AS
    # `label` `:NNN` — it writes `systemd install/start at `:NNN``, so the label-to-ref regex the
    # dict is matched with cannot be anchored on it. That is exactly why it drifted unchecked: the
    # sentence cited `:1078-1080` (the download block) while the systemd install/start lives at
    # `:1101-1104`, and `main` had it right at `:526-528` before this change — a regression that only
    # the in-range arm could see. Pinned here by the phrase the sentence uses.
    systemd = re.search(r"systemd\s+install/start at `:(\d+)(?:-(\d+))?`", map_text)
    assert systemd is not None, (
        f"the runbook map no longer cites the systemd install/start line — re-anchor this pin: {map_text!r}"
    )
    s_start = int(systemd.group(1))
    s_stop = int(systemd.group(2) or s_start)
    s_block = installer[s_start - 1 : s_stop]
    assert any(re.search(r"svc\.sh install", line) for line in s_block), (
        "the runbook cites the systemd install/start at "
        f":{s_start}-{s_stop}, which carries no `svc.sh install` — the systemd block is at "
        f"{[i + 1 for i, line in enumerate(installer) if 'svc.sh install' in line]}"
    )
    assert any(re.search(r"svc\.sh start", line) for line in s_block), (
        f"the same sentence names a START, and :{s_start}-{s_stop} carries no `svc.sh start`"
    )
    # ⛔ EVERY anchor must be found by name: a label the map stopped naming is how this pin would
    # silently degrade to checking nothing (the runbook writes some labels bare — `(forks :262` —
    # and some in backticks — `` `fallback_engaged` :160``, so both forms are matched).
    wrong: dict[str, tuple[int, list[int]]] = {}
    missing: list[str] = []
    for label, regex in anchors.items():
        m = re.search(rf"`?{re.escape(label)}`?\s*`:(\d+)(?:-\d+)?`", map_text)
        if m is None:
            missing.append(label)
            continue
        n = int(m.group(1))
        target = installer[n - 1] if 1 <= n <= len(installer) else ""
        if not re.search(regex, target):
            wrong[label] = (n, [i + 1 for i, line in enumerate(installer) if re.search(regex, line)])
    assert not missing, (
        f"the runbook's installer map no longer names {missing!r} with a line ref — re-anchor this "
        "pin (a label dropped from the map is a line map that stops being checked): " f"{map_text!r}"
    )
    assert not wrong, (
        "the runbook's installer line map no longer lands on what it names "
        "(re-derive the numbers from the installer): "
        + "; ".join(f"{k}: doc says :{n}, the anchor is at {actual}" for k, (n, actual) in wrong.items())
    )

    # ⛔ AND THE **SIBLING** BULLETS, WHICH THE MAP PIN ABOVE CANNOT SEE. Three refs sat OUTSIDE the
    # map bullet, so they were only range-checked (`1 <= n <= EOF`) — and an offset-shifted number
    # always passes a range check. All three had been shifted by a constant that matched main's
    # numbers plus a line delta, and one of them landed on the INSTALL disk guard
    # (`die "disk headroom: …"`) while its sentence named the uninstall block: a fixer sent there
    # edits the capacity guard on the destructive path, which is worse than no ref at all. They are
    # pinned by SENTENCE here so that class reds instead of sailing through.
    whole = "\n".join(lines)

    m = re.search(r"`--uninstall` deletes only what it can PROVE[^(]*\(`:(\d+)-(\d+)`", whole)
    assert m is not None, (
        "the runbook no longer cites the `--uninstall` span — re-anchor this pin rather than "
        "deleting it (an unpinned span is how it drifted onto the install disk guard)"
    )
    lo, hi = int(m.group(1)), int(m.group(2))
    span = "\n".join(installer[lo - 1 : hi])
    assert "# ── uninstall ──" in span, (
        f"the runbook's --uninstall span :{lo}-{hi} does not begin inside the uninstall section "
        f"(it starts at {installer[lo - 1]!r})"
    )
    assert 'if [ "$MODE" = uninstall ]' in span, (
        f"the runbook's --uninstall span :{lo}-{hi} does not contain the uninstall mode block"
    )
    assert installer[hi - 1].strip() == "fi", (
        f"the runbook's --uninstall span ends at :{hi} = {installer[hi - 1]!r}, not at the block's fi"
    )

    # The arch refusal, cited twice by NUMBER outside the map: `(:NNN, the MODE = install block)` and
    # `the refusal itself dies at :NNN`. Both were off by the same constant, one of them landing on a
    # comment line. One is a block start, the other is a `die` — checking them by shape, not range.
    m = re.search(r"`:(\d+)`, the `MODE = install`", whole)
    assert m is not None, "the runbook no longer cites the `MODE = install` block — re-anchor this pin"
    n = int(m.group(1))
    assert re.search(r'^if \[ "\$MODE" = install \]', installer[n - 1]), (
        f"the runbook cites :{n} as the `MODE = install` block, but that line is {installer[n - 1]!r}"
    )

    m = re.search(r"the refusal itself dies at `:(\d+)`", whole)
    assert m is not None, "the runbook no longer cites where the arch refusal dies — re-anchor this pin"
    n = int(m.group(1))
    assert "would register a DIFFERENT arch label" in installer[n - 1], (
        f"the runbook says the arch refusal dies at :{n}, but that line is {installer[n - 1]!r}"
    )

    # ⛔ THE FIFTH SIBLING SENTENCE, AND THE ONE THAT HAD DRIFTED RED-FREE AT THIS HEAD. The map
    # above re-derivation moved the runbook's `--uninstall` proof ref off `is_runner_install` and
    # onto `:268` — a `# shellcheck disable=SC1091` pragma inside `resolve_os_label()` — while the
    # function itself was 54 lines earlier (on `main` the sentence cited `:173`, and `:173` WAS the
    # function, so the re-derivation is what moved it). An operator sent to `:268` to check the "is
    # this provably a runner install?" proof lands in the OS-label resolver instead, which is
    # precisely the class the doc itself calls worse than no ref at all. Pinned by SENTENCE, not by
    # the `anchors` dict, because that dict's regex requires the ref to follow the label
    # immediately and this sentence spells it `` `is_runner_install` at `:NNN` ``.
    m = re.search(r"`is_runner_install` at `:(\d+)`", whole)
    assert m is not None, (
        "the runbook no longer cites `is_runner_install` by line — re-anchor this pin rather than "
        "deleting it (an unpinned ref is how it drifted into the OS-label resolver)"
    )
    n = int(m.group(1))
    assert re.search(r"^is_runner_install\(\)", installer[n - 1]), (
        f"the runbook cites :{n} as the `is_runner_install` proof, but that line is "
        f"{installer[n - 1]!r} (the definition is at "
        f"{[i + 1 for i, line in enumerate(installer) if re.search(r'^is_runner_install\\(\\)', line)]})"
    )


# ── 8a2. the REST of the runbook's installer refs (the map pin above reads ONE bullet) ─────────
def test_every_runbook_installer_ref_lands_on_the_line_it_names():
    """⛔ THE MAP PIN ABOVE READS THE FIRST BULLET; THE RUNBOOK CITES THE INSTALLER IN ALL OF THEM.

    `test_the_runbooks_installer_line_map_lands_on_what_it_names` starts at the first
    `install-ci-runner-x64.sh:NNN` and stops at the first blank line, so it pins ONE bullet of a
    section whose other bullets carry ~27 more bare `:NNN` refs — the same file, the same drift, and
    nothing watched them. Measured: the `--print-labels` bullet still said "the refusal itself dies
    at `:550`" after two commits had inserted 33 lines above it (`:550` is the comment `# every
    install.`, and the `die` is at `:583`) while the map bullet had been re-derived and stayed green.

    So every citation in the installer section is pinned here against what its sentence claims that
    line holds. The table is deliberately two-way: a citation this pin does not know is a FAIL (add
    it rather than leaving it unchecked), and an entry the runbook stopped citing is a FAIL too (the
    pin must not silently shrink). A number in `anchors` is therefore expected to move TOGETHER with
    the runbook when the installer shifts — re-derive both, which is exactly the manual step that
    was skipped. And because a number-keyed table cannot see a SWAP between two numbers it already
    knows, the claims in the sentence that broke are also re-checked from the sentence itself: a
    `MODE = …` block ref must land on that block's own `if [ "$MODE" = … ]` line, and "the refusal
    dies at `:NNN`" must land on a `die`, not on the comment that explains it.

    Non-vacuity (measured, each mechanism in isolation): citing a number the supply table does not
    know reds on the unknown-number check — "cites installer line(s) this pin does not know: [...]".
    Supply table entries that ACCEPT those lines and the two sentence checks still catch it on their
    own: the `MODE = install` claim reds when its ref lands on a comment instead of the
    `if [ "$MODE" = … ]` line, and the refusal claim reds when its ref lands on the comment instead of
    the `die`. A number this pin already knows, swapped for another known one, reds only the sentence check.

    ⛔ THE RANGE HALF IS PINNED BY CONTENT TOO, AND BY A RELATION, BECAUSE A NUMBER KEY CANNOT BE
    TRUSTED ALONE (review round 5). `range_ends` pins each span's TRAILING line(s) against a token
    its sentence names; the algebra bullet is additionally checked against the carve-outs span the
    next bullet calls "from that union" — the doc's own two numbers, one inside the other. That
    relation is not redundant: at the pre-fix head BOTH numbers were re-derived together and both
    were wrong (`:554-569` + a `range_ends` entry calibrated to `:569`), so every per-span check was
    green and the span certified itself. Measured at this head, one arm at a time: (a) shorten the
    doc to `:554-569` and leave the table — "cites installer RANGE(s) this pin does not know …
    [(554, 569)]"; (b) shorten BOTH the doc and its table entry back to the shipped pair — "label
    algebra span :554-569 does not CONTAIN the carve-outs span :578-594"; (c) leave both numbers
    and change the installer's end token (`installer:593`, `grep -qiE` → `grep -Eiq`) — "RANGE whose
    END is not the line that carries what the sentence names"; (d) put `:459` back in the WRITERS
    sentence outside the map region — "cites :459 as `resolve_os_label` … but that line is `case
    "$pages" in …`".
    """
    runbook = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text().splitlines()
    start = next(
        (i for i, line in enumerate(runbook) if "tools/install-ci-runner-x64.sh:" in line), None
    )
    assert start is not None, "the runbook no longer cites the installer — re-anchor this pin"
    end = next(
        (i for i in range(start + 1, len(runbook)) if runbook[i].startswith("## ")), len(runbook)
    )
    installer = INSTALLER.read_text().splitlines()

    # The installer line refs in this runbook section, including the bare `:NNN` the section writes
    # after naming the file once. The lookbehind keeps `config.sh:76-81` (a DIFFERENT file, cited in
    # the `--uninstall` paragraph) out. The numbers themselves are re-derived by the ref pin below;
    # they are deliberately NOT restated here, where the last hand-copied pair outlived its lines.
    # ⛔ THE END OF A RANGE IS CAPTURED AND CHECKED, not discarded. It used to be (`:448-\d+` matched,
    # end ignored), and that is exactly how a re-measurement that bumped STARTS left six ends stale —
    # three of them INVERTED (start > end) — while this pin stayed green and the sentences pointed at
    # lines they never named. A range that does not run forwards is now red.
    ref = re.compile(r"(?:install-ci-runner-x64\.sh|(?<![A-Za-z0-9_.\-])):(\d+)(?:-\d+)?")
    # ⛔ A RANGE'S END IS A SEPARATE CHECK, with its own two-group pattern — `ref` stays single-group
    # because the sentences below index it as a string. The end used to be matched and DISCARDED here,
    # which is how a re-measurement that bumped starts left six ends stale (three inverted) while this
    # pin stayed green: a range that does not run forwards is now red.
    range_ref = re.compile(r"(?:install-ci-runner-x64\.sh|(?<![A-Za-z0-9_.\-])):(\d+)-(\d+)")
    for line in runbook[start:end]:
        for rm in range_ref.finditer(line):
            lo, hi = int(rm.group(1)), int(rm.group(2))
            assert hi >= lo, (
                f"the runbook cites the installer range {rm.group(0)}, whose end precedes its start — "
                "re-derive BOTH numbers (ends drift when lines are inserted above them)"
            )
            assert hi <= len(installer), (
                f"the runbook cites {rm.group(0)}, past the installer's EOF ({len(installer)} lines)"
            )
            # ⛔ THE END MUST BE THE CLOSER OF THE BLOCK THE START OPENS — not merely "a line in the
            # file", and not merely "runs forwards". Measured: a re-measurement bumped six STARTS and
            # left the ENDS stale; three of the ends were then INSIDE a different (nested) block and
            # the rest were closing comments, while `start <= end` and `end <= EOF` both stayed true.
            # The file's style is what makes this decidable: mode blocks and functions start and end
            # at column 0, so the FIRST column-0 closer of the same kind at or after `lo` IS that
            # construct's end. A stale end cannot satisfy it.
            end_line = installer[hi - 1]
            stripped_end = end_line.strip()
            # ⛔ A NESTED-BRANCH TOKEN CANNOT END A RANGE, and an allow-list of closers cannot say so:
            # `else`/`elif`/`then`/`do` all fell through as "not a closer, nothing to check", which is
            # how FOUR wrong numbers stayed green (a range ending on `:489` = `else`, while the same
            # sentence cited `resolve_labels` at `:499` with its `}` at `:536`). Comments and plain
            # statements are legitimate ends for a comment/statement span, so this is a DENY-list of
            # branch tokens, not a widened allow-list of closers.
            assert not re.match(r"^(else|elif\b.*|then|do)$", stripped_end), (
                f"the runbook cites {rm.group(0)}, but :{hi} is {stripped_end!r} — a NESTED BRANCH, "
                "not the end of the construct the sentence names. Re-derive the END"
            )
            if stripped_end in ("}", "fi", "esac", "done"):
                # (a) AN INDENTED CLOSER ENDS A NESTED BLOCK, so the range must START inside one. This
                # is the shape that shipped: `:1492-1593` and `:1209-1390` both ended on an INDENTED
                # `fi` belonging to a sub-branch, with a column-0 block header as the start — a range
                # no reader can follow, and the first form of this assertion could not see it because
                # both numbers were individually plausible lines.
                if end_line != stripped_end:
                    assert installer[lo - 1] != installer[lo - 1].lstrip(), (
                        f"the runbook cites {rm.group(0)} as one block, but its end :{hi} is an "
                        f"INDENTED {stripped_end!r} (a nested branch) while its start :{lo} is at "
                        "column 0 — the end belongs to an inner construct, so re-derive it"
                    )
                else:
                    # (b) A COLUMN-0 CLOSER MUST BE THE END OF A CONSTRUCT THAT STARTS AT/OR AFTER THE
                    # RANGE'S START. `:386`-class drift — an end that closes a function 96 lines
                    # BEFORE the construct the sentence names — is invisible to a number-keyed table.
                    opener = {"}": r"^[A-Za-z_][A-Za-z0-9_]*\(\) \{",
                              "fi": r"^if ",
                              "esac": r"^case ",
                              "done": r"^(for|while|until) "}[stripped_end]
                    owner = next(
                        (i + 1 for i in range(hi - 2, -1, -1) if re.search(opener, installer[i])), None
                    )
                    assert owner is not None and owner >= lo, (
                        f"the runbook cites {rm.group(0)} as one block, but the {stripped_end!r} on "
                        f":{hi} closes the construct that starts at :{owner} — before this range — "
                        "so that end is not this block's"
                    )
    cited = {int(m.group(1)) for line in runbook[start:end] for m in ref.finditer(line)}
    assert cited, (
        "the runbook's installer section cites no installer line — re-anchor this pin rather than "
        "deleting it"
    )

    # cited number -> a regex the line at that number must match, i.e. what the sentence names
    anchors: dict[int, str] = {
1941: r'^  if \[ ! -f "\$unit_path" \]; then',  # systemd block header
1879: r'^    say "downloading \$url"',  # "registration at" (the block's first line)
        123: r"^# EXIT — the one distinction",  # "Exit codes (`:107-134`)"
281: r"VALIDATED ONCE, BEFORE THE MODE DISPATCH",  # the flag/--count validation
594: r"^is_runner_install\(\) \{",  # "the proof is `is_runner_install` at"
598: r"the fallback label: follow the gate's own state",  # "label resolution at"
        602: r"^fallback_engaged\(\) \{",
625: r'^case "\$\{CI_RUNNER_OS_LABEL:-off\}" in',  # the flag, validated once
630: r"^resolve_os_label\(\) \{",  # "resolve_os_label"
        662: r"^resolve_labels\(\) \{",
701: r"label algebra: the UNION",  # "the union's label algebra at"
725: r"^is_foreign_arch_label\(\) \{",  # "TWO NAMED CARVE-OUTS"
753: r"── status ──",  # the `--status` block
783: r"label-coverage — labels the workflows name",  # "the label-coverage block"
1123: r"label-coverage read NOTHING",  # no workflows -> exit 4
1131: r"could not read \$runs_on_unreadable",  # a partial read -> exit 4
1140: r"found NO runs-on label to check",  # zero labels -> exit 4
        # ⛔ A BARE `}` CANNOT ANCHOR A CLAIM ABOUT A SPECIFIC CONSTRUCT: it matches any of the file's
        # function ends, which is how `:386` (the DROP-IN writer's brace) stayed green for one review
        # round while the sentence promised `resolve_labels`. The number is kept here so the two-way
        # table stays complete, and the claim is re-checked against the CONSTRUCT below.
699: r"^\}$",  # "whose body ends at its `}` on"
1358: r"exit 5",  # the uncovered verdict
1380: r'MODE" = repair',  # "--repair-labels UNIONS" / the repair block
1387: r'^  if \[ "\$FALLBACK" = off \]; then',  # "--fallback off is REFUSED"
1405: r"UNREADABLE LABEL SET IS A REFUSAL",  # "An unreadable current label set is a REFUSAL"
1552: r"`relabelled` IS A CLAIM ABOUT THE SERVER",  # "relabelled … is a claim about the server"
1584: r'MODE" = labels',  # "`--print-labels`"
1611: r'MODE" = install',  # "the two mode blocks" / "only an install"
1616: r'\|\| die "this installer is for x86_64',  # "the refusal itself dies at"
1619: r"FORK HEADROOM FIRST",  # "forks"
1639: r"DISK NEXT",  # "disk"
1646: r"CPU LAST",  # "cpu/memory"
1669: r"^# ── uninstall",  # the span's first line ("`--uninstall` deletes only what it can PROVE")
1670: r'MODE" = uninstall',  # "`uninstall`"
1871: r'^for i in \$\(seq 1 "\$COUNT"\); do',  # "the scale loop"
1874: r"dry-run: would download",  # "the run at … is the dry-run echo"
1882: r'\[ "\$got" = "\$SHA256_LINUX_X64" \]',  # "sha256 pin" / "verify"
1885: r"registration-token",  # "token"
1890: r"^    set -- --unattended",  # "one argv"
1892: r'\./config\.sh "\$@"',  # "`config.sh`"
    }

    unknown = sorted(cited - anchors.keys())
    assert not unknown, (
        "the runbook cites installer line(s) this pin does not know — re-derive them against the "
        f"installer and add them to `anchors` rather than leaving them unchecked: {unknown}"
    )
    stale = sorted(anchors.keys() - cited)
    assert not stale, (
        "this pin still lists installer line(s) the runbook no longer cites — a pin over refs that "
        f"were re-derived or removed is pinning nothing: {stale}"
    )

    wrong: list[str] = []
    for n, expect in sorted(anchors.items()):
        assert 1 <= n <= len(installer), f"the runbook cites :{n}, past EOF ({len(installer)} lines)"
        if not re.search(expect, installer[n - 1]):
            actual = [i + 1 for i, line in enumerate(installer) if re.search(expect, line)]
            wrong.append(f":{n} is {installer[n - 1].strip()!r} (anchor is at {actual})")
    assert not wrong, (
        "the runbook cites an installer line that is not what the sentence names — re-derive the "
        "number (and this pin's entry) from the installer: " + "; ".join(wrong)
    )

    # ⛔ THE SHAPE CHECK EARLIER IN THIS TEST CANNOT SEE EVERY WRONG END. An end that IS a column-0
    # closer of a construct that genuinely starts inside the range satisfies it, even when the
    # SENTENCE names a later one. Measured at this head, both of these passed every shape assertion
    # above and were shipped:
    #   `label resolution at :451-505` — `:505` is a column-0 `}` closing `resolve_os_label` (:483),
    #     which really does start inside the range, while the same sentence names `resolve_labels`
    #     (:515) three words later and pins ITS closer on `:552`;
    #   `registration at :1665-1666` — `:1666` is not a closer at all, and the same sentence names
    #     `:1668`, `:1673` and `:1675`, all of which fall OUTSIDE the range it writes.
    # So every span's END is pinned by CONTENT here, two-way exactly like `anchors`: a cited span this
    # table does not know is a FAIL (add it), and an entry the runbook stopped citing is a FAIL too
    # (a pin over refs nobody writes is pinning nothing).
    range_ends: dict[tuple[int, int], list[str]] = {
        # exit codes, through "0 does not mean covered"
        (123, 155): [r"erosion to zero"],
        # label resolution: `fallback_engaged` + `resolve_os_label` + `resolve_labels` to ITS close
        (598, 699): [r'^  LABELS="\$LABELS\$OS_LABELS"$', r"^\}$"],
        # the OS-label flag, validated once — the `case` through its `esac`
        (625, 628): [r'die "CI_RUNNER_OS_LABEL must be off', r"^esac$"],
        # ⛔ THE UNION'S LABEL ALGEBRA IS ALL FOUR READERS, NOT THE FIRST ONE. This entry used to pin
        # `is_host_label`'s `return 1`/`}` — i.e. it was calibrated to the doc's WRONG end `:569`, so
        # the table CERTIFIED a span that stops two predicates short of what "the union's label
        # algebra" is (review round 5, F2). `list_has` (:571), `is_foreign_arch_label` (:578-584) and
        # `is_version_pinned_hosted_label` (:592-594) all follow, and the NEXT bullet cites `:578-594`
        # as living inside this union — a span cannot contain its own sibling. The end is the version
        # pin's `grep` and its brace.
        (701, 741): [r"grep -qiE", r"^\}$"],
        # the two carve-out predicates: foreign-arch, then the version pin's own `grep`
        (725, 741): [r"grep -qiE", r"^\}$"],
        # the `--status` block, through its `exit 0` and closing `fi`
        (753, 1360): [r"^  exit 0$", r"^fi$"],
        # the label-coverage block: its header `say` to the uncovered verdict
        (783, 1358): [r"exit 5"],
        # the repair block: its mode line through `exit "$rc"` and the closing `fi`
        (1380, 1573): [r'exit "\$rc"', r"^fi$"],
        # the `--fallback off` refusal itself: the `die`, then the `fi` that closes it
        (1387, 1389): [r"only UNIONS", r"^  fi$"],
        # the install guards, through the memory-headroom `say`
        (1611, 1667): [r"headroom: cpu ok", r"^fi$"],
        # `--uninstall` deletes only what it can PROVE
        (1669, 1796): [r'^  exit "\$rc"$', r"^fi$"],
        # registration: the sha256 pin through `config.sh`
        (1879, 1892): [r'\./config\.sh "\$@"'],
        # systemd install/start: `svc.sh install` through `svc.sh start`
        (1941, 1955): [r"svc\.sh start"],
    }

    spans = {
        (int(m.group(1)), int(m.group(2)))
        for line in runbook[start:end]
        for m in range_ref.finditer(line)
    }
    unknown_spans = sorted(spans - range_ends.keys())
    assert not unknown_spans, (
        "the runbook cites installer RANGE(s) this pin does not know — re-derive the end against "
        f"the installer and add the span rather than leaving it unchecked: {unknown_spans}"
    )
    stale_spans = sorted(range_ends.keys() - spans)
    assert not stale_spans, (
        "this pin lists installer range(s) the runbook no longer cites — a pin over refs that were "
        f"re-derived or removed is pinning nothing: {stale_spans}"
    )

    bad_spans: list[str] = []
    for (lo, hi), expect in sorted(range_ends.items()):
        assert 1 <= hi <= len(installer), (
            f"the runbook cites :{lo}-{hi}, past EOF ({len(installer)} lines)"
        )
        window = installer[hi - len(expect) : hi]
        if not all(re.search(e, line) for e, line in zip(expect, window, strict=True)):
            bad_spans.append(
                f":{lo}-{hi} ends at {[x.strip() for x in window]!r} (expected {expect!r})"
            )
    assert not bad_spans, (
        "the runbook cites a RANGE whose END is not the line that carries what the sentence names — "
        "re-derive both ends (and this pin's entry) from the installer: " + "; ".join(bad_spans)
    )

    # ⛔ THE TABLE ABOVE IS KEYED BY NUMBER, SO IT CANNOT SEE A SWAP BETWEEN TWO NUMBERS IT ALREADY
    # KNOWS (both are cited somewhere, both land on something). The two claims in the broken
    # sentence are therefore re-checked from the SENTENCE, which is what a reader actually follows.
    region_text = "\n".join(runbook[start:end])

    # "the `MODE = install` block" must point at THAT block's own `if [ "$MODE" = … ]` line — the
    # failure this whole file warns about ("a fixer sent to :327 edits the capacity guard on the
    # destructive path") is exactly a mode ref landing one guard away.
    mode_refs = list(re.finditer(r"`MODE = (install|uninstall|repair|labels)`", region_text))
    assert mode_refs, "the runbook no longer names a `MODE = …` block — re-anchor this pin"
    for m in mode_refs:
        mode = m.group(1)
        before = re.findall(ref, region_text[max(0, m.start() - 120): m.start()])
        assert before, (
            f"the runbook's `MODE = {mode}` sentence cites no installer line — re-anchor this pin"
        )
        n = int(before[-1])
        assert re.search(rf'^if \[ "\$MODE" = {mode} \]', installer[n - 1]), (
            f"the runbook sends a reader to :{n} for the `MODE = {mode}` block, but that line is "
            f"{installer[n - 1].strip()!r} — re-derive the number for THAT block"
        )

    # "the refusal itself dies at `:NNN`" must point at the `die` that refuses, not at a comment
    # explaining it (the pre-fix `:550` was `# every install.`).
    dies = list(re.finditer(r"dies at `:(\d+)`", region_text))
    assert dies, "the runbook no longer points at the arch refusal — re-anchor this pin"
    for m in dies:
        n = int(m.group(1))
        assert 1 <= n <= len(installer), f"the runbook cites :{n}, past EOF ({len(installer)} lines)"
        assert re.search(r"\bdie\b", installer[n - 1]), (
            f"the runbook says the refusal 'dies at :{n}', but that line is "
            f"{installer[n - 1].strip()!r} — a comment, not the refusal"
        )

    # ⛔ "`resolve_labels` `:NNN`, whose body ends at its `}` on `:NNNNN`" — THE CLAIM A NUMBER-KEYED
    # TABLE CANNOT CHECK. `:NNN` of a bare `}` matches ANY of this file's function ends, so the pin was
    # green while the sentence promised `resolve_labels`'s brace and pointed at `write_unit_dropin`'s
    # (96 lines before `resolve_labels` even begins — a body cannot end before its header). The claim
    # is therefore re-checked against the CONSTRUCT it names: the cited end must be a `}` whose owning
    # `name() {` header is the cited header.
    m = re.search(r"`resolve_labels` `:(\d+)`, whose body ends at its `\}` on `:(\d+)`",
                  " ".join(region_text.split()))
    assert m is not None, (
        "the runbook no longer states where `resolve_labels`'s body ends — re-anchor this pin rather "
        "than deleting it (an unpinned end is how it drifted onto another function's brace)"
    )
    head, tail = int(m.group(1)), int(m.group(2))
    assert re.search(r"^resolve_labels\(\) \{", installer[head - 1]), (
        f"the runbook cites :{head} as the `resolve_labels` header, but that line is "
        f"{installer[head - 1].strip()!r}"
    )
    assert installer[tail - 1] == "}", (
        f"the runbook says `resolve_labels`'s body ends on :{tail}, but that line is "
        f"{installer[tail - 1].strip()!r} — not a closing brace"
    )
    owner = next(
        (i + 1 for i in range(tail - 1, -1, -1)
         if re.search(r"^[A-Za-z_][A-Za-z0-9_]*\(\) \{", installer[i])),
        None,
    )
    assert owner == head, (
        f"the runbook says the body ending on :{tail} is `resolve_labels`'s, but that brace closes "
        f"the function whose header is :{owner} — the end belongs to a DIFFERENT construct"
    )

    # ⛔ AND THE ALGEBRA SPAN MUST CONTAIN THE SPAN THE NEXT BULLET CITES (review round 5, F2). This
    # is the runbook's OWN contradiction: "the union's label algebra at `:A-B`" is followed by "TWO
    # NAMED CARVE-OUTS from that union (:C-D)". A span that stops at `is_host_label`'s brace cannot
    # contain the carve-out predicates the next bullet says live INSIDE the union — and that is the
    # state this head shipped, because the doc's end AND the end-content entry were re-derived
    # together and were both wrong, so a per-span content check on the end alone still read green.
    # The RELATION between the two spans is what fails here.
    flat_region = " ".join(region_text.split())
    algebra = re.search(r"the union's label algebra at `:(\d+)-(\d+)`", flat_region)
    assert algebra is not None, (
        "the runbook no longer cites the union's label algebra as a span — re-anchor this pin rather "
        "than deleting it (an unpinned span is how it stopped two predicates short of its own name)"
    )
    carve_outs = re.search(r"TWO NAMED CARVE-OUTS[^`]*?\(`?:(\d+)-(\d+)`?\)", flat_region)
    assert carve_outs is not None, (
        "the runbook no longer cites the carve-outs span — re-anchor this pin rather than deleting it"
    )
    a_lo, a_hi = int(algebra.group(1)), int(algebra.group(2))
    c_lo, c_hi = int(carve_outs.group(1)), int(carve_outs.group(2))
    assert a_lo <= c_lo and c_hi <= a_hi, (
        f"the runbook's label algebra span :{a_lo}-{a_hi} does not CONTAIN the carve-outs span "
        f":{c_lo}-{c_hi} that the very next bullet calls 'from that union' — the algebra block runs "
        "through its last predicate, so re-derive its end (checking the two numbers against the "
        "installer ONE AT A TIME does not catch this: both were wrong together)"
    )

    # ⛔ ONE CITATION OUTSIDE THE MAP REGION IS KEYED TO A NUMBER TOO, so no table above reaches it:
    # the `CI_RUNNER_OS_LABEL` section's WRITERS sentence. It cited `:459` on the pre-rebase head —
    # a COMMENT inside the "validated ONCE" block — while `resolve_os_label` was at `:467`, and the
    # same page cited `:467` for the same function twice, so the page contradicted itself and nothing
    # read it (review round 5, F4). Pinned by the SENTENCE the operator follows.
    flat = " ".join(line.strip() for line in runbook)
    m = re.search(r"`resolve_os_label` in `tools/install-ci-runner-x64\.sh` \(`:(\d+)`\)", flat)
    assert m is not None, (
        "the runbook no longer cites `resolve_os_label`'s line in the WRITERS sentence — re-anchor "
        "this pin rather than deleting it (an unpinned number is how it drifted onto a comment)"
    )
    n = int(m.group(1))
    assert re.search(r"^resolve_os_label\(\) \{", installer[n - 1]), (
        f"the runbook cites :{n} as `resolve_os_label` in its WRITERS sentence, but that line is "
        f"{installer[n - 1].strip()!r} — re-derive the number from the installer"
    )


# ── 8b. the citations the runbook's map does NOT cover ──────────────────────────────────────
def test_every_installer_citation_outside_the_runbook_lands_on_the_symbol_it_names():
    """⛔ THE MAP PIN ABOVE COVERS ONE BULLET; THE REST OF THE TREE CITES THE INSTALLER TOO.

    `tools/runner_autoscale.py`, `tests/test_runner_autoscale.py`,
    `tests/test_runner_tool_contract.py` and `MEMORY.md` all point at installer lines by NUMBER and
    name the symbol in the same sentence (`die()`, `resolve_labels`, the matrix-expression refusal,
    the repair's whole-set relabel). Two reviews found those wrong — `:153` was `-h|--help` and
    `:208` was `fallback_engaged()`, a DIFFERENT seam — while every pinned ref in the runbook still
    landed, so nothing went red. Every installer edit above them shifts them again; that is exactly
    the class this arm makes red instead of silent.

    ⛔ `tests/test_runner_tool_contract.py` WAS THE ONE THIS ENUMERATION MISSED, and its docstring
    claimed the opposite scope ("the rest of the tree cites the installer too"). It quoted the
    installer's matrix-expression refusal and cited `:759-764` — correct on `origin/main`, where that
    paragraph really is at `:759-765`. This PR inserts 177 lines above it (`main:761` → `head:938`),
    so the citation silently became the label-coverage `awk` reader while every OTHER installer
    citation in the tree was re-derived by the same commit. Nothing reddened, because the file was
    not in the loop. `range_ends` below closes the second half of that gap: `land()` reads `:N`
    only, so a `:N-M` citation is half-checked — its END can stop short of the construct the
    sentence names and still pass.

    Deliberately NOT pinned here: this file's OWN historical cites (`:2984`, `:3776`, `:5087`) — they
    quote pre-PR heads as provenance ("the runbook grew by six lines, `:299` and …"), so they must
    NOT move when the installer does; re-deriving them would falsify the record. The installer's
    self-citations are pinned separately (8c).

    Non-vacuity: pointing either `die()` citation back at `:153` (the help flag) reds it, leaving the
    repair-range citation on the pre-PR `:241-256` (the tail of `resolve_labels`) reds it, and
    reverting the tool-contract citation to `:759-764` reds BOTH the landing arm and "cites
    installer RANGE(s) this pin does not know".
    """
    installer = INSTALLER.read_text().splitlines()

    def land(file: str, n: int, expect: str) -> None:
        assert 1 <= n <= len(installer), f"{file} cites :{n}, past EOF ({len(installer)} lines)"
        line = installer[n - 1]
        assert re.search(expect, line), (
            f"{file} cites install-ci-runner-x64.sh:{n} but that line is {line.strip()!r}, not the "
            "symbol the sentence names — re-derive the number"
        )

    # The citations in the enumerated files, and the symbol the sentence around them names. The `:NNN`
    # sometimes sits on the NEXT line (`install-ci-runner-x64.sh::resolve_labels` then ``:232``), so
    # the window is two lines each side rather than the cited line alone.
    known = {
        "die()": r"^die\(\)",
        "resolve_labels": r"^resolve_labels\(\)",
        # The matrix-expression refusal. Its paragraph OPENS on the cited range's first line, which
        # is the line `land()` reads (`:N`, never the `-M` end — the END is `range_ends`'s job).
        "REFUSES an expression rather than skipping it": r"THE EXTRACTION COULD NOT READ IS",
    }
    # ⛔ A RANGE CITATION'S START CAN LAND WHILE ITS END IS WRONG — the class that cost four rounds
    # on the runbook map above (`range_ends` there). `land()` only ever sees `:N`, so a span cited as
    # `:N-M` is half-checked: an end that stops short of the construct its sentence names, or one
    # re-derived to a plausible closer, passes. Pinned by CONTENT at the END, two-way exactly like
    # the runbook's table: a range this one does not know is a FAIL (add it), and an entry nothing
    # cites any more is a FAIL too.
    range_ends: dict[tuple[str, int, int], str] = {
        # the matrix-expression refusal paragraph: its header through "the choice every other arm
        # here already made", which is where the citing docstring's quotation continues into.
        (
            "tests/test_runner_tool_contract.py",
            1090,
            1095,
        ): r"the choice every other arm here already made",
    }
    spans: set[tuple[str, int, int]] = set()
    for rel in (
        "tools/runner_autoscale.py",
        "tests/test_runner_autoscale.py",
        "tests/test_runner_tool_contract.py",
    ):
        lines = (REPO_ROOT / rel).read_text().splitlines()
        cited = 0
        for i, line in enumerate(lines):
            for r in re.finditer(r"install-ci-runner-x64\.sh:(\d+)-(\d+)", line):
                spans.add((rel, int(r.group(1)), int(r.group(2))))
            for m in re.finditer(r"install-ci-runner-x64\.sh:(\d+)", line):
                window = "\n".join(lines[max(0, i - 2): i + 3])
                named = [rx for key, rx in known.items() if key in window]
                assert named, (
                    f"{rel}:{i + 1} cites install-ci-runner-x64.sh:{m.group(1)} but names no symbol "
                    f"this pin knows — add it to `known` rather than leaving the ref unchecked: "
                    f"{line.strip()}"
                )
                n = int(m.group(1))
                land(f"{rel}:{i + 1}", n,
                     named[0] if len(named) == 1 else f"(?:{'|'.join(named)})")
                cited += 1
        assert cited, f"{rel} no longer cites an installer line — re-anchor this pin"

    unknown_spans = sorted(spans - range_ends.keys())
    assert not unknown_spans, (
        "a cross-file citation points at an installer RANGE this pin does not know — re-derive the "
        "end against the installer and add the span rather than leaving it half-checked: "
        f"{unknown_spans}"
    )
    stale_spans = sorted(range_ends.keys() - spans)
    assert not stale_spans, (
        "this pin lists installer range(s) no cross-file citation writes any more — a pin over refs "
        f"nobody cites is pinning nothing: {stale_spans}"
    )
    bad_ends: list[str] = []
    for (rel, lo, hi), expect in sorted(range_ends.items()):
        assert 1 <= hi <= len(installer), (
            f"{rel} cites :{lo}-{hi}, past EOF ({len(installer)} lines)"
        )
        if not re.search(expect, installer[hi - 1]):
            bad_ends.append(
                f"{rel} :{lo}-{hi} ends at {installer[hi - 1].strip()!r} (expected {expect!r})"
            )
    assert not bad_ends, (
        "a cross-file citation points at a RANGE whose END is not the line that carries what its "
        "sentence names — re-derive both ends from the installer: " + "; ".join(bad_ends)
    )

    # `MEMORY.md` cites the REPAIR's range (the whole-set relabel that drops a version pin).
    memory = (REPO_ROOT / "MEMORY.md").read_text()
    repair = re.search(r"the repair \(`(?:tools/)?install-ci-runner-x64\.sh:(\d+)-\d+`\)", memory)
    assert repair, "MEMORY.md no longer cites the repair's line range — re-anchor this pin"
    land("MEMORY.md", int(repair.group(1)), r'^if \[ "\$MODE" = repair \]')


# ── 8b-ter. the runbook's refs OUTSIDE its pinned map section ────────────────────────────────
def test_the_memory_bound_bullet_names_installer_symbols_instead_of_line_numbers():
    """⛔ A REF OUTSIDE THE PINNED SECTION IS A REF NOBODY RE-DERIVES.

    The `MemoryMax` bullet cited the knob's two consumers as `:1510` and `:342`. Both were CORRECT at
    the head that wrote them, and nothing watched them: the installer-ref pin above spans the
    runbook's line-map section only (its `start` is the first `tools/install-ci-runner-x64.sh:NNN`,
    its `end` the next `## `), so a number written anywhere else in this 1.2k-line doc is unpinned —
    the drift class #13781 exists to close, reopened by its own follow-up. Measured at the pre-fix
    head: rewriting `:1510` to `:1526` (a stale-by-shift ref) leaves this whole suite GREEN, because
    no assertion reads the bullet. The readers here are operators tuning a LIVE `MemoryMax=` on
    serving units, where the bullet's own sentence says the mistake kills in-flight jobs.

    So the bullet names the SYMBOLS the installer writes — `mem_need_gb=` (the box headroom
    arithmetic) and `MEM_MAX_GB=` (the live per-unit cap the knob multiplies into) — and this arm
    reds if a line number is reintroduced. Non-vacuity, measured on the pre-fix text: it reds on
    `[":1510", ":342"]` and on both symbol assertions.
    """
    doc = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text().splitlines()
    start = next(
        (i for i, line in enumerate(doc) if line.startswith("- **`MemoryMax` bounds ONE unit")), None
    )
    assert start is not None, (
        "the runbook no longer carries the `MemoryMax` bullet — re-anchor this pin rather than "
        "deleting it"
    )
    bullet: list[str] = [doc[start]]
    for line in doc[start + 1:]:
        if not line.strip() or line.startswith("- "):
            break
        bullet.append(line)
    text = "\n".join(bullet)

    # ⛔ BOTH SYMBOLS, and each is the thing an operator greps the installer for — an edit that keeps
    # the prose but drops a symbol sends them back to a number nobody re-derives.
    assert "mem_need_gb=" in text, (
        "the bullet no longer names `mem_need_gb=`, the headroom arithmetic that reads the knob: "
        f"{text!r}"
    )
    assert "MEM_MAX_GB=" in text, (
        "the bullet no longer names `MEM_MAX_GB=`, the live per-unit cap the knob multiplies into: "
        f"{text!r}"
    )
    refs = re.findall(r"(?<![A-Za-z0-9_.\-]):\d+\b", text)
    assert not refs, (
        "the `MemoryMax` bullet cites installer line(s) this doc's pin does not cover — the pin's "
        "region is the line-map section, so a number here is re-derived by nobody. Name the symbol "
        f"instead: {refs}"
    )


# ── 8b-bis. the PLAN's positional refs ───────────────────────────────────────────────────────
def test_the_plans_positional_refs_land_on_the_constructs_they_name():
    """⛔ NOTHING PINNED `docs/plans/`, AND THIS FILE DROVE TWO ROUNDS OF DRIFT.

    The plan header instructs a lane to EXECUTE it, and its step 11 is the load-bearing one: the
    drop-in write must sit *"immediately after the `fi` at `:NNN`"*, outside the
    `[ ! -f "$UNIT_DIR/$(unit_for "$name")" ]` guard. The plan's own `[R2-fix: P1]` records why:
    inside the guard, the whole of an already-installed fleet is uncovered. Yet the number drifted
    twice — once because it predated a re-measurement, and again when a LATER COMMIT IN THIS PR
    inserted five lines above the guard and moved the `fi` from 1686 to 1691. Every installer pin
    stayed green, because none of them reads the plan.

    So this arm pins the two refs that carry a guarantee rather than a description of the code:
    the `fi` the write follows, and the `--uninstall` span whose end must include the exit. It is
    deliberately NOT a blanket pin of every `:NNN` in the plan — many of those cite OTHER files
    (`config.sh`, `runner_autoscale.py`, this suite) and a two-way table over them would be mostly
    noise. The symbol-keyed discipline of 8b still governs the files it enumerates.

    Non-vacuity: pointing the `fi` claim back at 1686 (the pre-`c9e8b11e98` number) reds it — that
    line is a comment, and the first code line below it is the `if`, not `write_unit_dropin`.
    """
    plan = (
        REPO_ROOT / "docs" / "plans" / "2026-11-19-issue-13774-runner-unit-restart-and-memory-bound.md"
    ).read_text()
    installer = INSTALLER.read_text().splitlines()

    fi_refs = set(re.findall(r"immediately after the `fi` at `:(\d+)`", plan))
    assert fi_refs, "the plan no longer states where the drop-in write sits — re-anchor this pin"
    problems = []
    for n in sorted(int(x) for x in fi_refs):
        assert 1 <= n <= len(installer), f"the plan cites :{n}, past EOF ({len(installer)} lines)"
        if installer[n - 1].strip() != "fi":
            problems.append(f":{n} is {installer[n - 1].strip()!r}, not the install guard's `fi`")
            continue
        # the write must be the FIRST code line after that `fi` — comments and blanks skipped
        nxt = next(
            (line for line in installer[n:] if line.strip() and not line.strip().startswith("#")),
            "",
        )
        if 'write_unit_dropin "$name"' not in nxt:
            problems.append(
                f"the first code line after the `fi` at :{n} is {nxt.strip()!r}, not the drop-in write"
            )
    assert not problems, (
        "the plan tells the next lane to place the drop-in write after a line that is not the guard's "
        "`fi` — re-derive it (and the installer's line map) rather than shifting the number: "
        + "; ".join(problems)
    )

    # the `--uninstall` span: its header through the `fi` that closes the block, so its END covers
    # the exit rather than stopping at a comment inside the deleting branch.
    span = re.search(r"uninstall loop \(`:(\d+)-(\d+)`\)", plan)
    assert span, "the plan no longer cites the uninstall block's span — re-anchor this pin"
    lo, hi = int(span.group(1)), int(span.group(2))
    assert "── uninstall" in installer[lo - 1], (
        f"the plan cites the uninstall block at :{lo}, which is {installer[lo - 1].strip()!r}"
    )
    assert installer[hi - 1].strip() == "fi" and installer[hi - 2].strip().startswith("exit "), (
        f"the plan cites the uninstall block as ending at :{hi}, which is "
        f"{installer[hi - 1].strip()!r} — it must be the `fi` after the `exit`"
    )


# ── 8c. the installer's OWN self-citations ──────────────────────────────────────────────────
def test_the_installers_own_self_citations_land_on_the_line_they_name():
    """⛔ THE INSTALLER CITES ITSELF, AND THOSE REFS WERE THE SAME WRONG-TARGET CLASS.

    Two refs inside `tools/install-ci-runner-x64.sh` point at its own lines by number, and both
    pointed at the wrong one at this head: "the false PASS this file forbids at `:42-46`" (`:42-46`
    is the OVERRIDES union/refusal paragraph; the arch rule is `:62-69`) and "`set -o pipefail` is
    on (`:77`)" (`:77` is a `--print-labels` USAGE row; `set -uo pipefail` is `:101`). Neither is
    covered by any other pin — an operator sent to `:42-46` for the rule that a foreign arch marker
    is a false PASS reads a paragraph about the fallback label instead.

    Pinned here the way the cross-file pin does it: the citing COMMENT PARAGRAPH names the
    construct, and the line it points at must contain it. A self-citation whose paragraph names
    nothing in `known` FAILS (add the fragment) and a `known` fragment nothing cites FAILS (the pin
    must not silently shrink).

    Non-vacuity: the pre-fix pair reds both ways — `:42-46` is not the `ARCH LABELS ARE NOT
    INTERCHANGEABLE` block, and `:77` is not `set -uo pipefail`.
    """
    src = INSTALLER.read_text().splitlines()

    # (a fragment of the citing comment paragraph, a regex the CITED line must match)
    known: list[tuple[str, str]] = [
        ("the false PASS this file forbids", r"ARCH LABELS ARE NOT INTERCHANGEABLE"),
        # ⛔ THE `set -o pipefail` SELF-CITATION WENT WITH THE HELPER IT DESCRIBED. It pinned the
        # `*.yml`/`*.yaml` glob reader's `pipefail` hazard; that reader was replaced by the
        # label-coverage extractor, which does not depend on a matched glob at all — a read that
        # finds nothing is `exit 4` rather than a silent empty set. Re-anchor this pin to that
        # reader if the globbing path ever comes back.
        # the writer section names `resolve_os_label` and cites its own line for it (#10275)
        ("THE FLAG HAS TWO SIDES IN THIS TREE", r"^resolve_os_label\(\) \{"),
    ]

    # contiguous `#` runs (blank lines and code end a paragraph, which is what keeps a phrase from
    # claiming a citation in an unrelated block further down)
    blocks: list[tuple[int, int, str]] = []
    first: int | None = None
    for i, line in enumerate([*src, ""]):
        if line.lstrip().startswith("#"):
            if first is None:
                first = i
        elif first is not None:
            blocks.append((first, i, "\n".join(src[first:i])))
            first = None

    def block_of(idx: int) -> str:
        for begin, stop, text in blocks:
            if begin <= idx < stop:
                return text
        return src[idx]

    ref = re.compile(r"(?<![A-Za-z0-9_.\-]):(\d+)(?:-\d+)?")
    seen = 0
    used: set[int] = set()
    for i, line in enumerate(src):
        if not line.lstrip().startswith("#"):
            continue
        for m in ref.finditer(line):
            n = int(m.group(1))
            paragraph = block_of(i)
            claimed = [k for k, (frag, _) in enumerate(known) if frag in paragraph]
            assert claimed, (
                f"install-ci-runner-x64.sh:{i + 1} cites its own line :{n} but its paragraph names "
                "no construct this pin knows — add the sentence fragment to `known` rather than "
                f"leaving the ref unchecked: {paragraph!r}"
            )
            assert 1 <= n <= len(src), (
                f"install-ci-runner-x64.sh:{i + 1} cites :{n}, past EOF ({len(src)} lines)"
            )
            landed = [k for k in claimed if re.search(known[k][1], src[n - 1])]
            assert landed, (
                f"install-ci-runner-x64.sh:{i + 1} cites install-ci-runner-x64.sh:{n} as "
                f"{known[claimed[0]][0]!r}, but that line is {src[n - 1].strip()!r} — re-derive the "
                "number"
            )
            used.update(claimed)
            seen += 1

    assert seen, "the installer no longer cites its own lines — re-anchor this pin"
    silent = sorted(k for k in range(len(known)) if k not in used)
    assert not silent, (
        "a self-citation this pin lists is gone from the installer — a pin over refs that were "
        f"re-worded or removed is pinning nothing: {[known[k][0] for k in silent]}"
    )


# ── 8c-ii. the call graph the prose DESCRIBES must be the one the script RUNS ───────────────
def test_the_os_label_resolvers_documented_call_graph_matches_its_real_call_sites():
    """⛔ A SCRIPT WHOSE DESIGN ARGUMENT IS ITS COMMENTS MAY NOT SHIP A FALSE CALL-GRAPH CLAIM.

    Two surfaces in the installer (the §*THE FLAG HAS TWO SIDES* reach list and the
    "validated ONCE" rationale above the `case`) stated that `resolve_os_label` is "reached only
    from `resolve_labels`" and that "`--status` never calls it". Both are FALSE at this head and
    always were: `--status` calls the resolver DIRECTLY for its intent read (`:511`, inside the
    `$MODE = status` block), which is why `resolve_os_label` prints its `os-label: auto DECLINED …`
    line in `--status` at all. The same claim sat in the runbook's WRITERS sentence.

    WHY IT MATTERED ENOUGH TO PIN: that sentence is the file's ONLY explanation of why the
    `CI_RUNNER_OS_LABEL` value is validated before the mode dispatch instead of inside the
    resolver — a reader who believes `--status` never reaches the resolver draws the wrong
    conclusion about the check's placement AND about the resolver's missing `*)` arm. This PR is
    what introduced both the direct call and the prose, so the premise was inverted inside the
    change that shipped it.

    NOT A TEXT SCRAPE (agent-infra#1426). The claim is checked against the MEASURED call graph:
    the call sites are read from non-comment lines, the enclosing region of each is derived from
    the file's own mode dispatch, and the resolver's arm set is read from its body. The prose is
    then required to AGREE with whatever was measured — in BOTH directions, so the pin still bites
    if the direct call is ever removed and the paragraphs keep asserting it.

    Non-vacuity (measured against the pre-fix file): the banned-phrase arm reds on the old
    `:296-297` ("reached only from") and the agreement arm reds on the old §*TWO SIDES* paragraph
    and the old runbook WRITERS paragraph (both reach lists omit `--status`), while the direct
    `--status` call site already exists in the code they describe.
    """
    src = INSTALLER.read_text().splitlines()
    runbook = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text()
    # non-comment lines only: a `resolve_os_label` inside a `#` explanation is not a call site
    code = [(i, ln) for i, ln in enumerate(src, 1) if not ln.lstrip().startswith("#")]

    def first(pattern: str) -> int:
        for i, ln in code:
            if re.match(pattern, ln):
                return i
        raise AssertionError(f"the installer no longer has a line matching {pattern!r}")

    resolver_def = first(r"^resolve_os_label\(\)\s*\{")
    labels_def = first(r"^resolve_labels\(\)\s*\{")
    status_open = first(r'^if \[ "\$MODE" = status \]; then$')
    status_close = next(
        i for i, ln in code if i > status_open and ln == "fi"
    )

    calls = [i for i, ln in code if re.match(r"^\s*resolve_os_label\s*$", ln)]
    assert calls, "`resolve_os_label` is defined but never called — this pin would be vacuous"
    in_labels = [i for i in calls if labels_def < i < status_open]
    in_status = [i for i in calls if status_open < i < status_close]
    assert in_labels, (
        "`resolve_labels` no longer calls `resolve_os_label` — the install/repair/--print-labels "
        "reach the comments describe is gone, so re-derive this pin instead of deleting it"
    )
    direct = bool(in_status)

    # ── the other half of the corrected rationale: the resolver has no `*)` arm to complain with,
    # which is WHY the unknown-value refusal has to live above the mode dispatch.
    resolver_body = [ln for i, ln in code if resolver_def < i < labels_def]
    assert not [ln for ln in resolver_body if re.match(r"^\s*\*\)", ln)], (
        "`resolve_os_label` now carries a `*)` arm — the 'validated ONCE, before the dispatch' "
        "rationale in the installer was written for a resolver that cannot refuse an unknown "
        "value on its own; re-derive the comment and this pin"
    )

    # ── (1) the false statement itself, on every comment line in the installer
    banned = (r"reached only from `resolve_labels`", r"`--status` never calls it")
    for i, ln in enumerate(src, 1):
        for pat in banned:
            assert not re.search(pat, ln), (
                f"install-ci-runner-x64.sh:{i} claims {pat!r}, but the measured call sites are "
                f"{calls} with {in_status} inside the `$MODE = status` block ({status_open}-{status_close})"
                " — a false call-graph claim, in the one file whose design argument IS its comments"
            )

    # ── (2) the reach SENTENCE must AGREE with the measured graph, both ways. Scoped to the
    # sentence that names the reach (`reached from `resolve_labels``) plus the two lines it may
    # wrap onto, so a `--status` elsewhere in the header cannot satisfy it by accident.
    def reach_sentence(lines: list[str], artifact: str) -> str:
        hits = [j for j, ln in enumerate(lines) if "reached from `resolve_labels`" in ln]
        assert len(hits) == 1, (
            f"{artifact} should carry exactly ONE sentence stating `resolve_os_label`'s reach — "
            f"found {len(hits)}; re-derive this pin rather than deleting it"
        )
        return "\n".join(lines[hits[0] : hits[0] + 3])

    for artifact, lines in (
        ("tools/install-ci-runner-x64.sh", src),
        ("docs/ops/ci-runner-x64.md", runbook.splitlines()),
    ):
        text = reach_sentence(lines, artifact)
        assert ("`--status`" in text) is direct, (
            f"{artifact}'s reach sentence for `resolve_os_label` "
            f"{'OMITS' if direct else 'still CLAIMS'} `--status`, but the script's measured call "
            f"sites are {calls} — inside the `$MODE = status` block ({status_open}-{status_close}) "
            f"the calls are {in_status}. The prose and the code must agree in both directions."
        )


# ── 8d. the label assertion FIVE OTHER FILES send a reader to ───────────────────────────────
def test_the_label_assertion_other_files_cite_lands_on_it():
    """⛔ THIS FILE'S OWN LINE NUMBERS ARE CITED FROM OUTSIDE IT, AND NOTHING PINNED THEM.

    Four fleet workflows and the mirror test in `tests/test_reporting_workflow_concurrency.py` send a
    reader to `tests/test_ci_runner_x64_install.py:NNN` for the assertion that the installer never
    hands `config.sh` a foreign arch marker or a version pin. This PR's module docstring grew, the
    assertion moved and the old number became a BLANK LINE — so all five comments then pointed at
    nothing, and none of the three pins above could see them: all three read INSTALLER refs. A
    blank-line target is worse than a stale one, because the reader concludes the assertion is gone.

    Two-way over the scanned surface, like the installer pins: a citing file this pin does not know
    FAILS (add it rather than leaving it unchecked), a known site that stopped citing FAILS (the pin
    must not silently shrink), and every citation must land on the ONE line that makes the claim and
    agree with the others. The scan is bounded to `.github/workflows` (the surface carrying these
    comments) plus the mirror test — globbing every file under `tests/` for this class would read
    ~48 MB per run and cover nothing further.

    ⚠️ The mirror test cites the assertion by SYMBOL, not by line (it was re-pointed in #10525's
    "two more unpinned tree cites made symbol-form" commit, because a `:NNNN` cite here re-staled the
    moment this module's docstring grew). It is therefore still SCANNED — a new `:NNNN` from it reds
    `unknown` — but it is not in `known`, because there is no number left for this pin to land.

    Non-vacuity (measured): the pre-fix refs red on the landing check — the old number is an empty
    line — and re-pointing only SOME of the five reds on the agreement check.
    """
    here = Path(__file__).read_text().splitlines()
    assertion = r'^\s*for alien in \("self-hosted-arm64", "ARM64", "ubuntu-24\.04", "ubuntu-22\.04"\):$'

    known = {
        ".github/workflows/availability-liveness.yml",
        ".github/workflows/availability-watchdog.yml",
        ".github/workflows/ci-check-repair.yml",
        ".github/workflows/ci-queue-health.yml",
    }
    scanned = [
        *(REPO_ROOT / ".github" / "workflows").glob("*.yml"),
        *(REPO_ROOT / ".github" / "workflows").glob("*.yaml"),
        # ⛔ THE MIRROR IS STILL SCANNED BUT NO LONGER IN `known`: it cites this file by
        # SYMBOL now (`::test_the_os_label_is_opt_in_and_no_fallback_arm_can_drop_it`), which
        # cannot re-stale, so there is no number here for this pin to check — and requiring it in
        # `known` made the pin over a citation that no longer exists (#10525, the `stale` arm
        # redded). Keeping it in `scanned` is what keeps that true: re-introducing a `:NNNN` cite
        # from the mirror lands in `unknown` and forces a decision instead of drifting quietly.
        REPO_ROOT / "tests" / "test_reporting_workflow_concurrency.py",
    ]
    ref = re.compile(r"tests/test_ci_runner_x64_install\.py:(\d+)")
    cited: dict[str, list[int]] = {}
    for path in sorted(scanned):
        assert path.is_file(), f"the pin's own scan surface is missing: {path}"
        rel = str(path.relative_to(REPO_ROOT))
        for line in path.read_text().splitlines():
            for m in ref.finditer(line):
                cited.setdefault(rel, []).append(int(m.group(1)))

    unknown = sorted(set(cited) - known)
    assert not unknown, (
        "file(s) cite this test file's line numbers and this pin does not know them — add them to "
        f"`known` rather than leaving the refs unchecked: {unknown}"
    )
    stale = sorted(known - set(cited))
    assert not stale, (
        "this pin still lists file(s) that no longer cite this test file — a pin over refs that "
        f"were re-worded or removed is pinning nothing: {stale}"
    )

    lands = [i + 1 for i, line in enumerate(here) if re.match(assertion, line)]
    assert len(lands) == 1, (
        f"expected exactly one alien-label assertion in this file, found {lands} — re-anchor this "
        "pin to the assertion those five comments describe"
    )
    hits = {n for numbers in cited.values() for n in numbers}
    assert hits == set(lands), (
        f"{sorted(cited)} cite tests/test_ci_runner_x64_install.py:{sorted(hits)} as the alien-label "
        f"assertion, but it lives at {lands} — re-point every citation (they must also agree with "
        "each other, or the mirror has silently diverged)"
    )


# ── 8e. this file's citations INTO the runbook ──────────────────────────────────────────────
def test_every_runbook_citation_in_this_file_lands_on_what_it_names():
    """⛔ THE RUNBOOK IS EDITED OFTEN; THIS FILE'S CITATIONS INTO IT WERE NEVER PINNED.

    The installer→runbook direction has two pins above. The runbook→THIS-FILE direction had none,
    which is how `test_a_foreign_arch_marker_is_dropped_so_the_repair_still_heals` came to quote the
    runbook's "the manual heal that re-applies this arch's marker" while citing two lines that are a
    row of the measurement table and the `## Known residuals` heading. Four docstrings cite the
    runbook; the whole set is pinned here, two-way, so the next runbook edit reds instead of leaving
    a quotation whose citation points somewhere else.

    Non-vacuity (measured): with the pre-fix number the landing check reds on its own — those two
    lines are a `test (c)` row of the measurement table and the `## Known residuals` heading, and
    neither says "re-applies".
    """
    here = Path(__file__).read_text().splitlines()
    doc = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text().splitlines()

    # cited start line -> a regex the CITED RANGE must match, i.e. the sentence quoted here
    anchors: dict[int, str] = {
        95: r"DROPS the whole class on re-registration",
        626: r"A foreign arch marker",
        915: r"install-ci-runner-x64\.sh --repair-labels` re-applies\s+this arch's marker",
        # 8g's docstring quotes the phantom-test-name relay; anchored on the TEST NAME it names,
        # so a future shift of that sentence reds here instead of leaving the quotation adrift.
        1040: r"test_the_changes_job_carries_no_job_scope_env",
        # 8h-bis quotes the label-contract table for the pre-mitigation absolute it pins: the two
        # rows a comment about what the pool CLAIMS must land on (the pair, and `:26` alone).
        25: r"\*\*GitHub-hosted, plus — as a temporary mitigation",
        26: r"^\| `ubuntu-24\.04` \| 10 \| \*\*GitHub-hosted, plus — as a temporary mitigation",
    }

    ref = re.compile(r"docs/ops/ci-runner-x64\.md:(\d+)(?:-(\d+))?")
    cited: dict[int, int] = {}
    for line in here:
        for m in ref.finditer(line):
            start = int(m.group(1))
            cited[start] = int(m.group(2) or start)
    assert cited, "this file no longer cites the runbook — re-anchor this pin rather than deleting it"

    unknown = sorted(set(cited) - anchors.keys())
    assert not unknown, (
        "this file cites runbook line(s) the pin does not know — re-derive them against the runbook "
        f"and add them to `anchors` rather than leaving them unchecked: {unknown}"
    )
    stale = sorted(anchors.keys() - set(cited))
    assert not stale, (
        "this pin still lists runbook line(s) nothing here cites — a pin over refs that were "
        f"re-worded or removed is pinning nothing: {stale}"
    )

    wrong: list[str] = []
    for start, end in sorted(cited.items()):
        assert 1 <= start <= end <= len(doc), (
            f"cites docs/ops/ci-runner-x64.md:{start}-{end}, past EOF ({len(doc)} lines)"
        )
        cited_text = "\n".join(doc[start - 1:end])
        if not re.search(anchors[start], cited_text):
            actual = [
                i + 1
                for i, line in enumerate(doc)
                if re.search(anchors[start], line) or re.search(anchors[start].replace(r"\s+", " "), line)
            ]
            wrong.append(f":{start}-{end} is {cited_text.strip()!r} (the sentence is at {actual})")
    assert not wrong, (
        "this file quotes the runbook but cites a line range that does not say it — re-derive the "
        "number from the runbook at this head: " + "; ".join(wrong)
    )


# ── 8g. the TEST NAMES the runbook advertises must exist ─────────────────────────────────
_RUNBOOK_TEST_REF = re.compile(r"(tests/[A-Za-z0-9_/]+\.py)::(test_[A-Za-z0-9_]+)")


def test_every_test_name_the_runbook_names_exists():
    """⛔ A RUNBOOK REFERENCE TO A TEST THAT DOES NOT EXIST READS AS CONFIRMATION.

    `docs/ops/ci-runner-x64.md:1040` told the operator the job-scope lever is a red check
    "`tests/test_ci_selection.py::test_the_changes_job_carries_no_job_scope_env`" — and no test of
    that name existed in the tree (the guard was
    `test_the_opt_in_is_step_scoped_so_no_env_sits_above_the_capstone_gate`). Nothing redded: the
    runbook→installer pins above check SYMBOLS in the installer, and no pin resolved a TEST name.
    So `pytest -k test_the_changes_job_carries_no_job_scope_env` collected **zero** tests and its
    green "no tests ran" is exactly what an operator reads as "the rule is enforced" (#10186
    review, FINDING 1 — the same relay-accuracy class, one surface out).

    Resolved against the AST rather than by collection: a name that is defined (or a class that
    holds it) passes, and a name that moved, was renamed, or never existed reds with the real
    names the file does define. Both directions are pinned — a reference to a missing FILE reds too.

    Non-vacuity, measured: restoring the pre-fix runbook text (the phantom name) reds this with the
    phantom reference named in the message; a reference to a file that does not exist reds the same
    way.
    """
    import ast  # local: a top-level import would shift this file's own cited line numbers (8d)

    doc = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text()
    refs = sorted(set(_RUNBOOK_TEST_REF.findall(doc)))
    assert refs, (
        "the runbook no longer names a test — re-anchor this pin rather than deleting it; a pin "
        "over an empty reference set checks nothing"
    )

    defined: dict[str, set[str]] = {}
    missing: list[str] = []
    for rel, name in refs:
        path = REPO_ROOT / rel
        if rel not in defined:
            if not path.exists():
                defined[rel] = set()
            else:
                tree = ast.parse(path.read_text(), filename=rel)
                defined[rel] = {
                    node.name
                    for node in ast.walk(tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                }
        if name not in defined[rel]:
            near = sorted(n for n in defined[rel] if name[:24] in n or n[:24] in name)
            missing.append(f"{rel}::{name}" + (f" (did you mean {near}?)" if near else ""))

    assert not missing, (
        "the runbook sends an operator to a test that does not exist — a `-k` filter over a phantom "
        "name collects zero tests and reads as confirmation. Rename the test to the advertised "
        "name (or fix the citation): " + "; ".join(missing)
    )


# ── 8h. `tools/` citations INTO the runbook ────────────────────────────────────────────────
_TOOLS_CITING_THE_RUNBOOK = (
    "tools/install-ci-runner-x64.sh",
    "tools/runner_autoscale.py",
    # #12071: `tools/ci_selection.py` cites the runbook's split-matrix measurement
    # row and the watchdog-kill sentence. It was OUTSIDE every pin, so the +10-line
    # insert in this PR left both cites pointing at a heading and a blank line and
    # nothing reded. Registered so the next shift does.
    "tools/ci_selection.py",
)

# cited landing line -> a regex the cited line (or range) must match, i.e. the sentence the
# citing comment names. Keyed by the runbook line the citation must point at at THIS head.
_TOOLS_RUNBOOK_ANCHORS: dict[int, str] = {
    13: r"^# x86_64 CI runners",
    25: r"\*\*GitHub-hosted, plus — as a temporary mitigation",
    26: r"^\| `ubuntu-24\.04` \| 10 \| \*\*GitHub-hosted, plus — as a temporary mitigation",
    90: r"still does \*\*not\*\* claim any",
    95: r"DROPS the whole class on re-registration",
    1018: r"^\| `40986603502`",
}


def test_every_tools_citation_into_the_runbook_lands_on_what_it_names():
    """⛔ THE RUNBOOK'S OWN EDIT BROKE TWO `tools/` CITATIONS AND NOTHING REDDED.

    This file's citations into the runbook are pinned (8e above), and so is the runbook→installer
    direction — but the `tools/*` → runbook direction had no pin at all, so when the ARM64/X64
    bullet grew the runbook by six lines, `tools/install-ci-runner-x64.sh:299` and
    `tools/runner_autoscale.py:31` kept citing `:61` for the "these runners deliberately **do not**
    claim any `ubuntu-<version>` label" rule while `:61` had become the `--fallback auto` paragraph
    (the sentence moved to `:67`). Both citations were CORRECT on `main` and wrong at this head —
    which is precisely why the numbers are pinned by CONTENT here and not trusted (#10186 review,
    FINDING 2).

    Three arms, all two-way: every fully-qualified citation in those files must be a landing line
    this pin knows (a new citation reds until it is anchored), every anchor must still be cited (a
    pin quietly shrunk to nothing reds), and each citation must land on the sentence it names — the
    failure message reports the line where that sentence actually is, so re-anchoring is mechanical.

    Known residual, stated rather than hidden: the runbook shorthand `` `:33-34` `` that follows a
    fully-qualified citation in the same sentence is NOT scanned (a bare `:NN` is ambiguous in a
    file that also cites installer lines by number).

    Non-vacuity, measured both arms: with the pre-fix number (`:61` in both files) the COVERAGE arm
    reds, reporting `[61]` as unanchored; with a simulated +6-line runbook shift the LANDING arm
    reds and names `:73` — the line the sentence actually moved to.
    """
    doc = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text().splitlines()
    ref = re.compile(r"docs/ops/ci-runner-x64\.md:(\d+)(?:-(\d+))?")

    cited: dict[tuple[str, int], int] = {}
    for rel in _TOOLS_CITING_THE_RUNBOOK:
        lines = (REPO_ROOT / rel).read_text().splitlines()
        for i, line in enumerate(lines):
            for m in ref.finditer(line):
                start = int(m.group(1))
                cited[(f"{rel}:{i + 1}", start)] = int(m.group(2) or start)
    assert cited, (
        "no `tools/` file cites the runbook any more — re-anchor this pin rather than deleting it"
    )

    unknown = sorted({start for _, start in cited} - _TOOLS_RUNBOOK_ANCHORS.keys())
    assert not unknown, (
        "a `tools/` citation points at a runbook line this pin does not anchor — read that line, "
        f"re-derive the number, and add it to `_TOOLS_RUNBOOK_ANCHORS`: {unknown}"
    )
    stale = sorted(_TOOLS_RUNBOOK_ANCHORS.keys() - {start for _, start in cited})
    assert not stale, (
        "this pin anchors runbook line(s) nothing in `tools/` cites any more — a pin over refs "
        f"that were re-worded or removed is pinning nothing: {stale}"
    )

    wrong: list[str] = []
    for (where, start), end in sorted(cited.items()):
        assert 1 <= start <= end <= len(doc), (
            f"{where} cites docs/ops/ci-runner-x64.md:{start}-{end}, past EOF ({len(doc)} lines)"
        )
        text = "\n".join(doc[start - 1:end])
        if not re.search(_TOOLS_RUNBOOK_ANCHORS[start], text):
            actual = [
                i + 1 for i, line in enumerate(doc) if re.search(_TOOLS_RUNBOOK_ANCHORS[start], line)
            ]
            wrong.append(f"{where} cites :{start} but that is {text.strip()!r} (the sentence is at {actual})")
    assert not wrong, (
        "a `tools/` comment sends a reader to a runbook line that does not say what the comment "
        "claims — re-derive the number from the runbook at this head: " + "; ".join(wrong)
    )


# ── 8h-ter. the BARE runbook shorthand (`:NNN` after the file is named) ─────────────

_SHORTHAND_CITING_FILES = (*_TOOLS_CITING_THE_RUNBOOK, "docs/ops/batch-integration.md")

#: The runbook's own name; its presence BEFORE a shorthand handle on the same line is what makes
#: that handle unambiguous (see `_last_md_ref`).
_RUNBOOK_NAME = "ci-runner-x64.md"

#: A backticked BARE handle — `:54-55`, `:806-812`. No file name, no digits before the colon.
_SHORTHAND_RE = re.compile(r"`:(?P<start>\d+)(?:-(?P<end>\d+))?`")

#: shorthand start line -> a regex the cited window must match (the sentence it names).
_SHORTHAND_RUNBOOK_ANCHORS: dict[int, str] = {
    54: r"the ARM64 VMs register `self-hosted, Linux, ARM64",
    939: r"The OPT-IN split \(`CI_SHARD_ROUTING=pool-split`\)",
    1059: r"three pool legs were killed at their own watchdogs",
}


def _last_md_ref(before: str) -> str | None:
    """The last `*.md` file named in `before`, so a shorthand handle resolves to ONE document."""
    names = re.findall(r"([A-Za-z0-9_./-]+\.md)", before)
    return names[-1].rsplit("/", 1)[-1] if names else None


def test_the_bare_runbook_shorthand_lands_on_what_it_names():
    """⛔ #12071's OWN +10-LINE INSERT MADE A BARE `:NNN` HANDLE STALE, AND NOTHING REDDED.

    `docs/ops/batch-integration.md` cites the runbook's "every pool-only departure" paragraph as a
    BARE `:773-779` after naming the file in prose — the shorthand form. The pin above explicitly
    leaves that shape unscanned ("a bare `:NN` is ambiguous"), so when this PR inserted ten lines at
    `:278` of the runbook, that handle kept pointing at `:773-779`, which is now item 2 (*"The pool
    is still the slower class for long legs"*) instead of item 4 (the pool-outage/pool-split
    exposure the sentence exists to name). A lane choosing a `runs-on:` class would have read the
    SPEED paragraph as the reason a pool-only label is refused — the wrong trade, from the
    paragraph cited to forbid it.

    Resolution is unambiguous here and only here: the handle is resolved against the LAST `*.md`
    named earlier on the same line. Two arms, both two-way — an unanchored handle reds until it is
    anchored, an anchor nothing cites reds (a pin quietly shrunk to nothing), and each handle must
    land on the sentence it names, with the message reporting where that sentence actually is.

    Non-vacuity, measured: with the pre-fix handle (`:773-779`) the COVERAGE arm (`assert not
    unknown`) reds first and names `[773]` — `773` is not a key of `_SHORTHAND_RUNBOOK_ANCHORS`, so
    the LANDING loop is never reached. The STALE arm is the second reporter: anchor `773` without
    re-citing it and it reds on `[783]`. The LANDING loop reports this revert in NEITHER
    configuration — which is why the attribution matters, and why "the LANDING arm reds" would have
    sent a fixer to an assert that cannot fire for the change they made. With the fixed handle all
    three arms pass.
    """
    doc = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text().splitlines()

    cited: dict[tuple[str, int], int] = {}
    for rel in _SHORTHAND_CITING_FILES:
        for i, line in enumerate((REPO_ROOT / rel).read_text().splitlines()):
            for m in _SHORTHAND_RE.finditer(line):
                if _last_md_ref(line[: m.start()]) != _RUNBOOK_NAME:
                    continue  # the handle belongs to a different document — out of scope
                start = int(m.group("start"))
                cited[(f"{rel}:{i + 1}", start)] = int(m.group("end") or start)

    assert cited, (
        "no file cites the runbook by BARE handle any more — re-anchor this pin rather than "
        "deleting it, because the shape returning silently is exactly what it guards"
    )

    unknown = sorted({start for _, start in cited} - _SHORTHAND_RUNBOOK_ANCHORS.keys())
    assert not unknown, (
        "a bare runbook handle points at a line this pin does not anchor — read that line, "
        f"re-derive the number, and add it to `_SHORTHAND_RUNBOOK_ANCHORS`: {unknown}"
    )
    stale = sorted(_SHORTHAND_RUNBOOK_ANCHORS.keys() - {start for _, start in cited})
    assert not stale, (
        "this pin anchors runbook line(s) nothing cites by bare handle any more — a pin over "
        f"refs that were re-worded or removed is pinning nothing: {stale}"
    )

    wrong: list[str] = []
    for (where, start), end in sorted(cited.items()):
        assert 1 <= start <= end <= len(doc), (
            f"{where} cites docs/ops/ci-runner-x64.md:{start}-{end}, past EOF ({len(doc)} lines)"
        )
        text = "\n".join(doc[start - 1:end])
        if not re.search(_SHORTHAND_RUNBOOK_ANCHORS[start], text):
            actual = [
                i + 1
                for i, line in enumerate(doc)
                if re.search(_SHORTHAND_RUNBOOK_ANCHORS[start], line)
            ]
            wrong.append(
                f"{where} cites :{start} but that window is {text.strip()[:120]!r} "
                f"(the sentence is at {actual})"
            )
    assert not wrong, (
        "a BARE runbook handle sends a reader to a line that does not say what the sentence "
        "claims — re-derive the number from the runbook at this head: " + "; ".join(wrong)
    )


# ── 8h-bis. the version-pin DROP's own prose cannot DENY the mitigation it cites ────────────
_VERSION_PIN_CITATION_RE = re.compile(r"docs/ops/ci-runner-x64\.md:(\d+)(?:-(\d+))?")

#: The flag the INSTALL side spells the mitigation with. A comment about the version-pin DROP that
#: never names it is describing the pre-2026-10-29 world, where dropping a pin was pure restoration.
_MITIGATION_FLAG = "CI_RUNNER_OS_LABEL"

#: Absolutes that were TRUE on `main` and are FALSE since the mitigation: `:26` of the runbook says
#: the pool claims `ubuntu-24.04` too, so a comment citing the table to prove the opposite now
#: refutes itself — the exact class this PR corrected on nine other surfaces.
_PRE_MITIGATION_ABSOLUTES = ("never one of these", "no workflow is starved by that")

#: The runbook's label-contract table — the two rows a comment about what the pool CLAIMS must land
#: on. A citation of `:13` (whose pool this is) is not a claim about the pin and is not in scope.
_VERSION_PIN_LABEL_ROWS = frozenset({25, 26})


def _version_pin_comment_sites() -> dict[str, str]:
    """The two comment blocks that describe the version-pin DROP, found by their own anchors.

    Located by CONTENT, never by line: the tool file has been re-derived numerically four times,
    and a pin keyed on a number reports the move instead of the defect.
    """
    lines = (REPO_ROOT / "tools" / "runner_autoscale.py").read_text().splitlines()

    head = next((i for i, ln in enumerate(lines) if "`ubuntu-24.04`-shaped labels" in ln), None)
    assert head is not None, (
        "`VERSION_PINNED_HOSTED_LABEL`'s comment lost its `ubuntu-24.04`-shaped opener — re-anchor "
        "this pin rather than deleting it"
    )
    const = next(
        (i for i in range(head, len(lines)) if lines[i].startswith("VERSION_PINNED_HOSTED_LABEL")),
        None,
    )
    assert const is not None, "`VERSION_PINNED_HOSTED_LABEL` itself is gone — re-anchor this pin"

    fn = next((i for i, ln in enumerate(lines) if ln.startswith("def _preserve_labels(")), None)
    assert fn is not None, "`_preserve_labels` is gone — re-anchor this pin"
    start = next(
        (i for i in range(fn, len(lines)) if "⛔ A VERSION-PINNED HOSTED LABEL" in lines[i]), None
    )
    assert start is not None, "`_preserve_labels` lost its version-pin paragraph — re-anchor this pin"
    stop = next(
        (i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("⛔")), len(lines)
    )
    return {
        "label-constant": "\n".join(lines[head:const]),
        "preserve-labels": "\n".join(lines[start:stop]),
    }


def _mitigation_denials(text: str, runbook: list[str]) -> list[str]:
    """Everything a DROP comment says that the 2026-10-29 mitigation made untrue.

    Three arms, each of which the pre-fix prose fails: it must NAME the flag (or it states the
    pre-mitigation default as if it still held), it must not repeat a pre-fix absolute, and every
    runbook citation in it must land on a row that records the mitigation — a comment sent to a row
    that contradicts it is worse than no citation, because the reader believes the fix is recorded.
    """
    problems: list[str] = []
    if _MITIGATION_FLAG not in text:
        problems.append(f"does not name `{_MITIGATION_FLAG}`, so it describes the pool as it was before 2026-10-29")
    mentioned = [a for a in _PRE_MITIGATION_ABSOLUTES if a in text]
    if mentioned:
        problems.append(f"still asserts the pre-mitigation absolute(s) {mentioned}")
    for m in _VERSION_PIN_CITATION_RE.finditer(text):
        lo = int(m.group(1))
        hi = int(m.group(2) or lo)
        if not (_VERSION_PIN_LABEL_ROWS & set(range(lo, hi + 1))):
            continue  # not a citation of the label-contract rows: no claim about the pin is made
        assert 1 <= lo <= hi <= len(runbook), f"cites :{lo}-{hi}, past EOF ({len(runbook)} lines)"
        span = "\n".join(runbook[lo - 1:hi])
        if "mitigation" not in span:
            problems.append(
                f"cites :{lo}-{hi}, which records no mitigation: {span.strip()!r}"
            )
    return problems


def test_the_version_pin_comments_do_not_deny_the_mitigation_they_cite():
    """⛔ THE DROP'S RATIONALE WAS TRUE ON `main` AND SELF-REFUTING AT THIS HEAD (#10275 review).

    Two comment sites said the pool *never* carries a version-pinned label and cited
    `docs/ops/ci-runner-x64.md:25-26` as the warrant — while `docs/ops/ci-runner-x64.md:26`, the row
    this very PR rewrote, says the pool claims `ubuntu-24.04` as the temporary #6897 mitigation. The
    PR had corrected that absolute on nine other surfaces (six workflow comments,
    `test_runner_tool_contract.py`, the runbook, `MEMORY.md`), so these two were the residue of a
    re-derivation that moved the numbers (1417 -> 272 / 1523) without re-pointing the claim.

    The `:1527-1529` half was the load-bearing one: *"no workflow is starved by that"* is FALSE under
    the mitigation — a job naming the label wants the hosted IMAGE, and during a hosted outage it
    cannot get one, which is the deadlock `CI_RUNNER_OS_LABEL` exists for. A maintainer reading the
    drop's rationale saw "harmless" thirty lines above the sentence naming it as a residual.

    Mutation: restore either pre-fix sentence -> the checker reports the pre-fix absolute and the
    missing flag; re-point a corrected sentence at a row that records no mitigation -> the citation
    arm reds alone. Both directions are executable below, so no arm of this pin rests on my word for
    it. Control: the real sites pass all three arms, so this is not a pin that "never" matches.
    """
    runbook = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text().splitlines()
    sites = _version_pin_comment_sites()
    assert set(sites) == {"label-constant", "preserve-labels"}, sorted(sites)
    bad = {name: _mitigation_denials(text, runbook) for name, text in sites.items()}
    assert not any(bad.values()), (
        "a version-pin comment still states the pre-mitigation absolute the runbook row it cites "
        "has refuted — scope it to the DEFAULT and name the suspension: "
        + "; ".join(f"{name}: {', '.join(v)}" for name, v in bad.items() if v)
    )

    # Non-vacuity, executable: the SAME checker must reject this PR's pre-fix prose (head
    # `ef26ae634`), sentence for sentence, or it is pinning nothing.
    pre_fix = {
        "label-constant": (
            "#: claims only `ubuntu-latest` and never one of these "
            "(`docs/ops/ci-runner-x64.md:25-26`), because a job that pins a version asks for the "
            "GitHub-hosted image specifically."
        ),
        "preserve-labels": (
            "dropped rather than preserved. The recorded invariant is that the pool claims "
            "`ubuntu-latest` and never an `ubuntu-<version>` (`docs/ops/ci-runner-x64.md:25-26`). "
            "Dropping it restores the invariant; no workflow is starved by that, because a job "
            "naming the label wants the GitHub-hosted image."
        ),
    }
    for name, text in pre_fix.items():
        assert _mitigation_denials(text, runbook), (
            f"{name}: the checker no longer sees the pre-fix defect it exists for — it would pass "
            "the very prose this test was written against."
        )

    # …and the CITATION arm, alone: a sentence that is otherwise blameless (names the flag, states
    # the DEFAULT, repeats no absolute) but sends the reader to `:25` — the `ubuntu-latest` row,
    # which records no mitigation — instead of the `ubuntu-24.04` row that does. Without this the
    # third arm could be dead code.
    #
    # ⛔ The ref is ASSEMBLED from two literals on purpose. The 8e pin above asserts that every
    # `docs/ops/ci-runner-x64.md:<line>` written in this file is a REAL citation, and this one is a
    # negative control, not a citation: pointing a reader at `:25` in prose would be a lie the
    # file's own pin cannot express.
    _MISDIRECTED_REF = "docs/ops/ci-runner-x64.md" + ":25"
    misdirected = (
        "The pool's DEFAULT is `ubuntu-latest`, never an `ubuntu-<version>` "
        f"({_MISDIRECTED_REF}); `CI_RUNNER_OS_LABEL=on|auto` suspends that for one label."
    )
    unreached = _mitigation_denials(misdirected, runbook)
    assert any("records no mitigation" in p for p in unreached), (
        "the citation arm no longer fires on a blameless sentence sent to a row that records no "
        f"mitigation: {unreached}"
    )


#: Files OUTSIDE the two runbooks that cite `python-ci.yml:<line>` for the `test-slow` header's
#: refusal-cost paragraph. The number those two files carried landed on the `Do NOT change it back`
#: prohibition — ~30 lines BELOW the paragraph's OPENER, which is the line the pin below requires —
#: and #6744's insert in the `test` job's `strategy` block then moved the whole block on top of
#: that, so a reader (or a fixer) sent there never found the refusal it was sent to read. NOTHING
#: read either file, so the drift shipped green. ⛔ No current number is restated here on purpose:
#: every insert above the paragraph, in either direction, moves it, and the anchor the pin requires
#: is not the prohibition; three attempts to keep a live number in this note went stale on the next
#: merge. The pin reads the citation from the FILE and resolves it against the workflow — trust a
#: red, not this note.
_REFUSAL_CITATION_SITES = (".github/workflows/ci.yml", ".github/actionlint.yaml")

#: `docs/ops/ci-wall-clock.md`'s own `python-ci.yml:<n>` citations, each paired with the text its
#: sentence is about. Separate from `_REFUSAL_CITATION_SITES` because the anchor differs: these
#: point at install/cache STEPS, not at the `test-slow` cost paragraph's opener, so one anchor cannot
#: serve both. (The postgres-extra install row, the falkor/torch install row, the arm-1 cache-key
#: row, the save-arm note — added with the `test-track-b` launch, whose save surface is a
#: `setup-python cache: pip` argument rather than an `actions/cache` step of its own — and the three
#: cache steps #11273's correction started citing: falkor's restore-only pip step, and the HF-cache
#: POSTs on falkor and the carve-out.)
#: ⚠ Named by ROW, not by section: every one sits in §2 today, and a §-number would re-stale on the
#: next section this doc gains — the same failure mode as the citations themselves.
#: ⚠ The four numbers the register STARTED with were re-anchored THREE times: once when #10962's merge
#: first brought the workflow forward, again after `origin/main`'s 113 further commits moved
#: every one of them (the falkor/torch row by −59, the three `test-record-postgres`-era rows by
#: +48…+56 — measured, not guessed), and again by #12051's PGDG step, which grew that job above both
#: `test-record-postgres` citations. ⛔ That last delta is deliberately NOT restated as a number: an
#: earlier draft of this very sentence said "+9 each" and the value at the merged head was +22, i.e.
#: the sentence re-staled exactly like the citations it describes. The numbers are re-derived from the
#: live file at each head; the COUNT of re-anchors is not a fact worth pinning. ⛔ NOT "every number": the three cache-step spans #11273
#: registered were ADDED by this correction in post-`origin/main` coordinates, so they were never
#: re-anchored at all (round-3 review, P3). The doc ALSO names the same constructs in prose (`Install package + the postgres extra`,
#: the `Cache pip dependency caches (#7612)` step's `with:` block, `install-cpu-torch` in the
#: `test-concurrency-falkor` install step) so a reader has a grep-able handle that outlives any
#: number — the number is the checkable claim, the construct name is the map.
#: ⛔ RE-ANCHOR AND RE-RUN: the arms below stop at the FIRST stale citation, so the one the CI log
#: names is only the head of a queue. A head that corrected exactly that one passed its own check and
#: still reds on the next entry — measured 2026-11-13, when `#12257`'s 25-line insert into
#: `surface-guard` shifted every citation BELOW it at once (the aggregate's `needs:` moved with them).
#: Every citation whose target sits AT OR BELOW the insert moved DOWN by 25; the ones above it did
#: not. Re-derive each from the workflow, never offset the old number by the insert's size.
_WALL_CLOCK_CITATION_ANCHORS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # #15262: the two install-command needles gained `-c .github/ci-constraints.txt`
    # (the extras no longer resolve unpinned from PyPI). This branch changed only the
    # NEEDLES — the line numbers here are `main`'s, re-derived on the forward merge of
    # the new base — so the doc's own prose (`.[test,postgres]`, `install-cpu-torch`
    # + `.[test,embeddings]`) still names what it points at and is not reworded with
    # the flag.
    ("python-ci.yml:4847",
     ("pip install -c .github/ci-constraints.txt -e '.[test,postgres]'",)),
    ("python-ci.yml:2966-2973",
     ("install-cpu-torch",
      "pip install -c .github/ci-constraints.txt -e '.[test,embeddings]'")),
    ("python-ci.yml:4837-4839", ("path: ~/.cache/pip", "key: pip-${{ runner.os }}-", "restore-keys:")),
    ("python-ci.yml:3251", ("cache: pip",)),
    # #11273 review (P1): the three citations that PR's correction ADDED. A citation outside this
    # register is an unchecked claim — the doc's arms only ever resolved the registered ones — so
    # adding it here is what puts a new citation under the pin instead of beside it. Each span is
    # anchored on `path:` as well as `uses:`, so a bare `uses: actions/cache@v4` line (there are
    # several in this workflow) cannot satisfy it from the wrong step.
    ("python-ci.yml:2959-2963", ("actions/cache/restore@v4", "path: ~/.cache/pip")),
    ("python-ci.yml:3004-3006", ("actions/cache@v4", "path: ~/.cache/huggingface")),
    ("python-ci.yml:3572-3574", ("actions/cache@v4", "path: ~/.cache/huggingface")),
)

#: The citation shape the completeness arm below reads — a line number or a line RANGE.
_WALL_CLOCK_CITATION_RE = r"python-ci\.yml:\d+(?:-\d+)?"

#: A BARE handle — `` `:226` ``, no filename — is the spelling #11273's P2 was WRITTEN in, and
#: `_WALL_CLOCK_CITATION_RE` cannot see it (that regex requires the `python-ci.yml:` prefix), so the
#: completeness arm is blind to it by construction. That is why the P2 was a defect at all: by this
#: doc's own convention an unqualified `:NNN` resolves to `python-ci.yml:<NNN>`, so `` `:226` ``
#: pointed at an unrelated comment in the `changes` job. ⛔ Scoped to the BACKTICKED form on
#: purpose: the doc is full of clock times (`23:11`, `04:04:04`), and a bare `\d:\d` over the whole
#: text would red on those instead of on a citation.
_WALL_CLOCK_BARE_HANDLE_RE = r"`:\d"


#: The numbers those three carried before this round — the non-vacuity population. Each has moved to a
#: DIFFERENT step since: they were ALREADY stale on `main` (the workflow has grown by thousands of
#: lines since — measured 4071 the week #6744 opened — so no count belongs in this note), which is why
#: nothing read them. The pin catches drift from ANY insert above the cited step, not from this
#: branch's.
_WALL_CLOCK_STALE_CITATIONS = ("python-ci.yml:3635", "python-ci.yml:2277-2282", "python-ci.yml:3624-3631")


def _unregistered_wall_clock_citations(
    text: str,
    anchors: tuple[tuple[str, tuple[str, ...]], ...] = _WALL_CLOCK_CITATION_ANCHORS,
) -> set:
    """Every `python-ci.yml:<n>` `text` quotes that `anchors` does not pin.

    The anchor loop in the pin below runs in ONE direction: it resolves each REGISTERED citation, so
    a citation the doc GAINS is an unchecked claim and reds nothing. That is how #11273 — the PR
    whose whole purpose was to correct stale citations — added three citations outside the register
    and took coverage from 4 of 4 to 4 of 7 with every arm still green. This helper is the reverse
    direction, so an unregistered citation is a red instead of a silent gap.
    """
    return set(re.findall(_WALL_CLOCK_CITATION_RE, text)) - {citation for citation, _ in anchors}

#: The sentence such a citation must land on — the FIRST line of the `test-slow` header's cost
#: paragraph (`# Cost when GitHub-hosted is healthy: none — the pool only wins these jobs while`). The
#: paragraph's own body states the outage consequence, and the refusal this pin ultimately serves is
#: the `test-slow` header's `Do NOT change it back to ubuntu-latest` line 30 further down; anchoring
#: the OPENER is deliberate, so a fixer who re-derives the number lands on the paragraph they mean
#: rather than on a line in the middle of it. Pinned by SENTENCE, like the refs in the runbook pin
#: below, so a number that keeps passing `1 <= n <= EOF` while landing elsewhere reds instead.
_REFUSAL_ANCHOR = "Cost when GitHub-hosted is healthy"

#: A DE-NUMBERED pointer: a `(file, marker, declaration)` triple for a `python-ci.yml` claim a graded
#: file makes in PROSE, where the number it used to carry could not be expressed at all.
#:
#: `.github/workflows/ci.yml` cited the `#11057 review P2` note inside python-ci.yml's own
#: `actions/checkout` step — the insertion that put that file's gate at `fetch-depth: 0` — as
#: `python-ci.yml:4234-4244`. That number was WRONG WHEN IT WAS WRITTEN (it landed on
#: `- uses: actions/checkout@v4`), and `_refusal_citation_problems` could not catch it as a second
#: target: its single anchor is the `test-slow` refusal paragraph's OPENER, so EVERY
#: `python-ci.yml:<n>` in these two files must be that line — a legitimate second citation target has
#: no spelling that satisfies it. Deleting the number was therefore the only way to get the arm green,
#: and it took the last GRADED pointer to that note with it (measured at `158ac4115e`: `ci.yml`'s
#: graded `python-ci.yml` population went from two cites to one, and nothing else in the repo reads
#: the note).
#: ⛔ A prose pointer is only better than a stale number if it RESOLVES. This register is what makes
#: it checkable: `_de_numbered_cite_problems` proves the sentence's claims one by one — the pointer
#: names the marker and states the `fetch-depth` claim in its OWN comment block; the marker occurs
#: exactly once in python-ci.yml; and the note sits inside an `actions/checkout` step whose own `with:`
#: declares the depth the sentence claims. Rewording the note, deleting it, repeating it, or changing
#: that checkout back to a shallow one reds here, which is the unverified state a number alone cannot
#: detect.
#: ⚠ No LIVE line number is restated in this note on purpose — that is exactly the rot this register
#: replaces (three attempts to keep a live number in `_REFUSAL_CITATION_SITES`' own note went stale on
#: the next merge). The `4234-4244` above is quoted as HISTORY, not as a claim: it is there to explain
#: why the number could not stay, and it is graded by nothing. What is graded is the pointer below.
_DE_NUMBERED_CITE_MARKERS: tuple[tuple[str, str, str], ...] = (
    (".github/workflows/ci.yml", "#11057 review P2", "fetch-depth: 0"),
)

#: A workflow STEP is a YAML LIST ITEM: it opens at a `- ` line and closes at the next `- ` line of
#: equal or shallower indent. ⛔ Structural, NOT key-based: a step's first key may be `name:`, `id:`,
#: `env:` or `if:` — all ordinary — and a `- uses: actions/checkout` spelled inside a `run: |` heredoc
#: is NOT a step. A key-based scan gets both of those wrong in opposite directions (false PASS on the
#: first, false RED on the second), which is why the resolver below reads indentation, never keys.
_STEP_ITEM_RE = re.compile(r"^(\s*)-\s")
_CHECKOUT_USES_RE = r"uses:\s*actions/checkout@"

#: A de-numbered POINTER's shape: a backticked `python-ci.yml` whose possessive is followed by the
#: construct a citation must resolve against (`'s own checkout step`, `'s note`). Scoped this tightly
#: ON PURPOSE — `ci.yml` names `python-ci.yml` 17 times and only ONE of them is a pointer; the other
#: sixteen are prose references (`carries the stack`, `scopes it`) and a `uses: …@v0.1.3` caller, so a
#: completeness arm over every bare mention would red a correct record.
_DE_NUMBERED_POINTER_RE = r"`python-ci\.yml`'s\s+(?:own\s+)?(?:checkout\s+)?(?:step|note)"

#: Where the pointer's SENTENCE ends. ⛔ An abbreviation is not a sentence end: `e.g.` inside the
#: cited clause cuts the piece before the depth it states, and the pin then reports a false RED whose
#: message ("no longer states the claim") is untrue. `re` has no variable-length lookbehind, so the
#: abbreviations this repo actually writes are listed explicitly; a NEW one is a one-line addition,
#: not a redesign.
#: ⚠ MEASURED COVERAGE of the contradiction check that stands behind this list — it refuses a piece
#: carrying MORE THAN ONE VALUE for the key, so it catches an absorbed second claim only when that
#: claim states a DIFFERENT depth. Absorption carrying the SAME value stays GREEN (the piece then
#: holds one value, and it is the other subject's) — a residual, recorded rather than papered over:
#: closing it needs subject attribution, not a substring rule.
_SENTENCE_SPLIT_RE = re.compile(r"(?<!e\.g\.)(?<!i\.e\.)(?<!vs\.)(?<=[.;])\s+")


def _enclosing_step(workflow: list[str], note: int) -> tuple[int, int] | None:
    """The `(start, end)` of the workflow STEP that encloses line index `note`, or None.

    `start` is the nearest preceding `- ` line shallower than the note itself, and `end` is the next
    `- ` line at or shallower than `start`'s indent.
    """
    note_indent = len(workflow[note]) - len(workflow[note].lstrip())
    start = None
    for j in range(note - 1, -1, -1):
        m = _STEP_ITEM_RE.match(workflow[j])
        if m and len(m.group(1)) < note_indent:
            start = j
            break
    if start is None:
        return None
    step_indent = len(workflow[start]) - len(workflow[start].lstrip())
    for j in range(start + 1, len(workflow)):
        m = _STEP_ITEM_RE.match(workflow[j])
        if m and len(m.group(1)) <= step_indent:
            return start, j
    return start, len(workflow)


def _comment_block(lines: list[str], index: int) -> tuple[int, int]:
    """The `(start, end)` of the contiguous `#` comment block that contains line `index`."""

    def _is_comment(k: int) -> bool:
        return bool(re.match(r"\s*#", lines[k]))

    start = index
    while start > 0 and _is_comment(start - 1):
        start -= 1
    end = index + 1
    while end < len(lines) and _is_comment(end):
        end += 1
    return start, end


def _comment_prose(block: list[str]) -> str:
    """A `#` comment block as ONE line of prose: `#` markers dropped, line wraps collapsed.

    ⛔ WHY THIS EXISTS. Every pointer in this register is matched with `_DE_NUMBERED_POINTER_RE`,
    whose `\\s+` happily spans a line break — but a PER-LINE scan can never see that, and a wrapped
    pointer is how prose wraps the moment the paragraph is reflowed. Measured before this helper
    existed: a NEWLY written pointer wrapped after `python-ci.yml`'s own` was invisible to BOTH arms
    (the register arm found no pointer at all and the completeness arm scanned line-by-line), so an
    unregistered prose claim was added with every gate green. The same shape is why #10275's check
    normalises whitespace before concluding a surface is clean.

    The `#` marker must go with the wrap: a reflow puts `# ` BETWEEN the words, and leaving it in
    turns `own` / `checkout step` into `own # checkout step`, which the regex still cannot join.
    """
    return " ".join(line.strip().lstrip("#").strip() for line in block).strip()


def _comment_runs(lines: list[str]) -> list[tuple[int, int]]:
    """Every maximal run of `#`-comment lines, as `[lo, hi)` half-open spans.

    ⛔ THE REGISTER'S CANDIDATE SET IS BUILT FROM THESE, not from line-wise regex hits. Building it
    from hits made a WRAPPED pointer invisible as a candidate: the regex's ``\\s+`` spans a line break,
    but a per-line scan cannot see that, so a second pointer wrapped across two `#` lines was never
    enumerated — while the completeness arm excused its block (the prose names the covered marker).
    Measured: the unwrapped second pointer reds the register, the wrapped one left BOTH arms green.
    One definition of "a block that carries a pointer", shared by both arms.
    """
    runs: list[tuple[int, int]] = []
    start = None
    for i, line in enumerate(lines):
        is_comment = line.lstrip().startswith("#")
        if is_comment and start is None:
            start = i
        elif not is_comment and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(lines)))
    return runs


def _declaration_re(indent: int, declaration: str) -> re.Pattern[str]:
    """The regex for `declaration` as a key at the given indent, whose line may carry a comment.

    ⛔ Anchored on the KEY and the VALUE, with the tail allowed to be a comment or quoted digits: this
    repo writes `fetch-depth: 0   # PR base SHA must be present for the diff` (in `ci.yml`'s
    `ci.yml:changes` checkout — cited by JOB, because #15408's header comment shifts its line), so a
    bare end-of-line anchor would red a correct depth-0 checkout. The indent is what
    keeps the match inside the cited step's own `with:` mapping instead of anywhere in the block.
    """
    key, _, value = declaration.partition(":")
    return re.compile(
        rf"\s{{{indent}}}{re.escape(key)}:\s*['\"]?{re.escape(value.strip())}['\"]?\s*(?:#.*)?$"
    )


def _cited_declaration_index(workflow: list[str], marker: str, declaration: str) -> int | None:
    """Index of the line where the CITED checkout's own `with:` declares `declaration`, or None.

    ONE implementation for the pin and for its control: a control that located the line by a rule of
    its own could mutate a line the pin never read, and "still green after the mutant" would then
    prove nothing. None covers every reason the pin cannot find it — zero or several marker notes, no
    enclosing step, no `with:` key, no declaration — because the pin does not need to tell them apart
    to refuse.

    ⛔ The search is bounded to the `with:` MAPPING: it stops at the first non-blank line shallower
    than the mapping's children, so an `env:` child, a `run: |` heredoc line at that indent, or a
    deeper nested step cannot satisfy it from the wrong place.
    """
    notes = [i for i, line in enumerate(workflow) if marker in line]
    if len(notes) != 1:
        return None
    span = _enclosing_step(workflow, notes[0])
    if span is None:
        return None
    start, end = span
    key_indent = len(workflow[start]) - len(workflow[start].lstrip()) + 2
    with_at = next(
        (k for k in range(start, end) if re.match(rf"\s{{{key_indent}}}with:\s*$", workflow[k])),
        None,
    )
    if with_at is None:
        return None
    pattern = _declaration_re(key_indent + 2, declaration)
    for k in range(with_at + 1, end):
        line = workflow[k]
        if not line.strip():
            continue
        if (len(line) - len(line.lstrip())) < key_indent + 2:
            break
        if pattern.match(line):
            return k
    return None


def _de_numbered_cite_problems(
    text: str,
    workflow: list[str],
    markers: tuple[tuple[str, str, str], ...] = _DE_NUMBERED_CITE_MARKERS,
) -> list[str]:
    """Every de-numbered `python-ci.yml` pointer in `text` that does not resolve to what it names.

    Three claims, because a prose pointer carries three and each can rot silently: the citing file
    must still carry the pointer and its sentence must still STATE the declaration it is graded
    against (else a rewrite to the opposite assertion reads green), the marker must occur exactly
    ONCE in python-ci.yml (else "which occurrence does the sentence cite?" is unanswerable, and
    excusing either one turns a rotted citation green), and it must sit inside the
    `actions/checkout` step whose own `with:` declares it.
    """
    problems: list[str] = []
    lines = text.splitlines()
    for rel, marker, declaration in markers:
        candidates: list[tuple[int, int, str]] = []
        for lo, hi in _comment_runs(lines):
            prose = _comment_prose(lines[lo:hi])
            if not re.search(_DE_NUMBERED_POINTER_RE, prose):
                continue
            candidates.append((lo, hi, prose))
        if not candidates:
            problems.append(
                "no longer carries the de-numbered `python-ci.yml` pointer this register covers — "
                "the claim behind the sentence is then unverified, which is the state the deleted "
                "line number was criticised for"
            )
            continue
        # ⛔ Scoped to the POINTER'S OWN SENTENCE, never the file and never the whole comment block.
        # The file is too wide (`ci.yml` spells `fetch-depth: 0` seven times elsewhere) AND so is the
        # block: this pointer's paragraph also says "… This job checks out at `fetch-depth: 0`", the
        # same VALUE for a DIFFERENT subject, 20 lines of one `#` run. A block test therefore stays
        # green over an opposite-claim rewrite of the cited clause — measured. So the block is split
        # into sentences and ONE piece must carry the pointer, the marker AND the declaration.
        # ⛔ THE POINTER IS SELECTED BY THE MARKER ITS SENTENCE NAMES, never by position in the file.
        # `pointers[0]` was the first form, and it graded exactly ONE pointer per file however many
        # the file carried: a SECOND pointer in another paragraph stayed ungraded — and because this
        # loop then resolved the FIRST one, rotting the original's cited clause to the opposite depth
        # left BOTH arms green (measured). Selecting by marker makes a second pointer that names the
        # same marker ambiguous (it cannot tell which the register covers) and leaves a second
        # pointer naming a DIFFERENT note to the completeness arm, which is that arm's job.
        #
        # ⛔ AND THE COUNT IS ON WRAP-NORMALISED PROSE, like the completeness arm: a second pointer
        # that is WRAPPED is still a second pointer, and a line-wise count does not see it — so the
        # duplicate this branch exists to refuse would be excused, the fail-open shape cycle 3 closed
        # for the UNWRAPPED case. ONE definition of "a pointer", shared by both arms.
        blocks: list[tuple[int, int, str]] = []
        multi = False
        for lo, hi, prose in candidates:
            if len(re.findall(_DE_NUMBERED_POINTER_RE, prose)) > 1:
                problems.append(
                    f"the pointer's own comment block at {rel}:{lo + 1}-{hi} carries more than one "
                    "de-numbered pointer — the register's marker cannot say which one this entry "
                    "covers, so a second pointer is registered nothing"
                )
                multi = True
                break
            blocks.append((lo, hi, prose))
        if multi:
            continue
        naming: list[tuple[int, int, str]] = []
        for lo, hi, prose in blocks:
            sentences = [
                piece
                for piece in _SENTENCE_SPLIT_RE.split(prose)
                if re.search(_DE_NUMBERED_POINTER_RE, piece)
            ]
            if any(marker in piece for piece in sentences):
                naming.append((lo, hi, sentences[0] if sentences else ""))
        if len(naming) > 1:
            problems.append(
                f"the {marker!r} marker is named by {len(naming)} de-numbered pointers in "
                f"{rel} (comment blocks {[lo + 1 for lo, _hi, _s in naming]}) — the register "
                "cannot tell which one this entry covers"
            )
            continue
        if not naming:
            problems.append(
                f"no de-numbered pointer in {rel} names the {marker!r} marker in its own sentence — "
                "the citation then resolves to no note at all"
            )
            continue
        lo, hi, _prose = naming[0]
        sentence = naming[0][2]
        # ⛔ PUNCTUATION-INDEPENDENT CONTRADICTION CHECK. The split is punctuation-based, so a rewrite
        # that swaps the terminal `;` for a comma MERGES the next sentence into this piece — and that
        # next sentence states the SAME key for a DIFFERENT subject ("… This job checks out at
        # `fetch-depth: 0`"). A substring test then reads the wrong subject's value as this note's
        # and reports GREEN over a cited clause that now claims a different depth. Two values for one
        # key in one sentence is not a claim this pin can grade, whichever one it happens to contain.
        _key = declaration.partition(":")[0]
        _values = set(re.findall(rf"{re.escape(_key)}:\s*['\"]?(\d+)", sentence))
        if len(_values) > 1:
            problems.append(
                f"the pointer at {rel}:{lo + 1} states more than one value for `{_key}` "
                f"in its own sentence {sorted(_values)} — the cited note's depth must be stated "
                "once, or this pin cannot tell which value is the cited one"
            )
            continue
        if declaration not in sentence:
            problems.append(
                f"the pointer at {rel}:{lo + 1} no longer states the `{declaration}` claim "
                "in its own sentence (the piece this pin grades ends at the first `.` or `;` that "
                "is not part of an abbreviation) — it would then grade a claim the sentence does "
                "not make"
            )
            continue
        notes = [i for i, line in enumerate(workflow) if marker in line]
        if not notes:
            problems.append(
                f"names the {marker!r} marker, and python-ci.yml no longer carries any line with it"
            )
            continue
        # ⛔ FAIL CLOSED ON AMBIGUITY. The marker is the register's only identity for the note, so a
        # second line carrying it makes the question unanswerable — and excusing either occurrence
        # turns a rotted citation green (measured: a duplicate mention inside the `changes` job's
        # depth-0 checkout masked the cited step going shallow).
        if len(notes) != 1:
            problems.append(
                f"the {marker!r} marker occurs {len(notes)}x in python-ci.yml "
                f"(lines {[n + 1 for n in notes]}) — the register cannot tell which occurrence the "
                "sentence cites; give the duplicate a distinct tag"
            )
            continue
        note = notes[0]
        span = _enclosing_step(workflow, note)
        if span is None:
            problems.append(
                f"the {marker!r} note at python-ci.yml:{note + 1} is not inside any workflow step"
            )
            continue
        start, end = span
        key_indent = len(workflow[start]) - len(workflow[start].lstrip()) + 2
        if not (
            re.match(rf"\s*-\s+{_CHECKOUT_USES_RE}", workflow[start])
            or any(
                re.match(rf"\s{{{key_indent}}}{_CHECKOUT_USES_RE}", line)
                for line in workflow[start + 1: end]
            )
        ):
            problems.append(
                f"the {marker!r} note at python-ci.yml:{note + 1} is not inside an "
                f"`actions/checkout` step (the step opens at python-ci.yml:{start + 1})"
            )
            continue
        if _cited_declaration_index(workflow, marker, declaration) is None:
            problems.append(
                f"the {marker!r} note at python-ci.yml:{note + 1} sits in a checkout step whose own "
                f"`with:` does not declare `{declaration}` — that is the claim the sentence makes"
            )
    return problems


def _unregistered_de_numbered_pointers(
    text: str, markers: tuple[tuple[str, str, str], ...] = _DE_NUMBERED_CITE_MARKERS
) -> list[tuple[int, str]]:
    """Every `python-ci.yml` prose POINTER in `text` that no register entry covers.

    The register loop is one-directional — it resolves each REGISTERED pointer — so a pointer this
    file GAINS is an unchecked claim that reds nothing. That is the hole the wall-clock doc's
    `_unregistered_wall_clock_citations` closes in the other direction, and the reason is the same:
    the PR whose whole purpose was correcting citations added three outside the register.

    ⛔ Coverage is STRUCTURAL — the pointer's own `#` comment block must name a registered marker —
    and not a proximity window: the arm and the register must agree on ONE definition of coverage.
    A ±N-line window (this arm used ±5, then ±1) disagrees with the register the moment the paragraph
    is rewrapped, and it then demands a register entry that already exists. The window also excused a
    new pointer written in the SAME paragraph, which is the likeliest place one appears.

    ⛔ SCANNED PER BLOCK, ON WRAP-NORMALISED PROSE (`_comment_prose`), not per line. A pointer
    WRAPPED across two `#` lines is still a pointer — and the per-line scan this replaced missed a
    newly written one entirely, which is a silent gap in the direction this arm exists to cover: the
    register arm reds a rewrap of the KNOWN pointer (its line-wise pointer list empties), but a NEW
    wrapped pointer beside it was graded by nothing (measured, then closed here).
    """
    covered = {marker for _rel, marker, _decl in markers}
    lines = text.splitlines()
    out: list[tuple[int, str]] = []
    seen_blocks: set[tuple[int, int]] = set()
    for i, line in enumerate(lines):
        if not re.match(r"\s*#", line):
            continue
        lo, hi = _comment_block(lines, i)
        if (lo, hi) in seen_blocks:
            continue
        seen_blocks.add((lo, hi))
        prose = _comment_prose(lines[lo:hi])
        m = re.search(_DE_NUMBERED_POINTER_RE, prose)
        if m is None or any(marker in prose for marker in covered):
            continue
        # Report the line the pointer STARTS on, so the message points at the sentence to fix and
        # not merely at the paragraph it lives in.
        out.append((lo + 1, " ".join(m.group(0).split())))
    return out


def _refusal_citation_problems(text: str, workflow: list[str]) -> list[str]:
    """Every `python-ci.yml:<n>` in `text` that misses the `test-slow` refusal-cost paragraph.

    The anchor is that paragraph's FIRST line — the one that states the outage consequence the
    refusal rests on. The literal prohibition (`Do NOT change it back …`) is a SEPARATE line 30
    further down, and it is pinned by its own reference in the runbook; a citation of the
    prohibition is therefore a miss here. The message says so plainly instead of calling the
    prohibition "not the refusal paragraph", which the tree would contradict.
    """
    problems: list[str] = []
    for m in re.finditer(r"python-ci\.yml:(\d+)", text):
        n = int(m.group(1))
        if not 1 <= n <= len(workflow):
            problems.append(f"cites python-ci.yml:{n}, past EOF ({len(workflow)} lines)")
            continue
        if _REFUSAL_ANCHOR not in workflow[n - 1]:
            problems.append(
                f"cites python-ci.yml:{n}, which is {workflow[n - 1].strip()!r} — not the first "
                f"line of the `test-slow` header's refusal-cost paragraph"
            )
    return problems


# ── 8. a missing installer is a FAIL, not a silent skip ─────────────────────────────────────
def test_the_runbooks_cross_file_refs_land_on_what_they_name():
    """Refs OUTSIDE the installer map were only range-checked, so they drifted silently.

    The runbook cites `.github/workflows/*.yml`, `scripts/ci_runner_gate.sh` and `config.sh` by line
    number, and the installer map pin above can only see refs INSIDE its own bullet. Measured when
    this pin was written: `mirror-images.yml` cited the arm64 comment at `:92` while the file had
    moved it to `:104` (this PR adds 12 net lines above it), and two `python-ci.yml` refs were
    ALREADY stale on `main` — the cited comment sat ~200 lines below the number. Each still passed
    the only check they had — `1 <= n <= EOF` — which an offset-shifted number always passes.

    Mutation: revert any of the five refs to its pre-fix number -> RED with the line it actually
    hit. A ref that lands two files away is worse than none: a fixer sent there edits workflow
    routing or a shell script the sentence never named.

    The pin reads TWO runbooks. `docs/ops/ci-runner-x64.md` carries the refs above; #6744 drifted
    the two `python-ci.yml` refs in `docs/ops/batch-integration.md`, which no gate read, so that
    file is pinned here too rather than in a second test that could be deleted independently.
    """
    runbook = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text()

    def at(rel: str, n: int) -> str:
        lines = (REPO_ROOT / rel).read_text().splitlines()
        assert 1 <= n <= len(lines), f"{rel} has {len(lines)} lines, the runbook cites :{n}"
        return lines[n - 1]

    # Who the pool's arm64-ness is (and why nothing depends on it).
    m = re.search(r"`mirror-images\.yml:(\d+)` records", runbook)
    assert m is not None, (
        "the runbook no longer cites `mirror-images.yml:<line>` for the arm64 measurement — "
        "re-anchor this pin rather than deleting it"
    )
    n = int(m.group(1))
    assert "orbctl run -m pi-runner uname -m" in at(".github/workflows/mirror-images.yml", n), (
        f"the runbook cites mirror-images.yml:{n} for the arm64 comment, but that line is "
        f"{at('.github/workflows/mirror-images.yml', n)!r}"
    )

    # The prohibition, and the reason for it.
    m = re.search(r"`\.github/workflows/python-ci\.yml:(\d+)`\s*\n?\s*is \"Do NOT change it back", runbook)
    assert m is not None, (
        "the runbook no longer cites `python-ci.yml:<line>` as the \"Do NOT change it back\" "
        "prohibition — re-anchor this pin"
    )
    n = int(m.group(1))
    assert "never to `self-hosted`" in at(".github/workflows/python-ci.yml", n), (
        f"the runbook cites python-ci.yml:{n} as the prohibition, but that line is "
        f"{at('.github/workflows/python-ci.yml', n)!r}"
    )

    m = re.search(r"recorded at `:(\d+)-(\d+)` \u2014 a `self-hosted` pin removes", runbook)
    assert m is not None, (
        "the runbook no longer cites the python-ci.yml span that records WHY a `self-hosted` pin is "
        "forbidden — re-anchor this pin"
    )
    lo, hi = int(m.group(1)), int(m.group(2))
    span = "\n".join((REPO_ROOT / ".github/workflows/python-ci.yml").read_text().splitlines()[lo - 1 : hi])
    assert "not answered" in span and "WAIT for a hosted runner" in span, (
        f"the runbook's python-ci.yml span :{lo}-{hi} does not record the reason it names "
        f"(pending-not-answered instead of a false red): {span!r}"
    )

    # The fourth ref, and the one that had NO pin: "Absence from the required aggregate's
    # `needs:`". It cited `:4441` — a comment three jobs above the list — so every commit above the
    # list silently moved it further away while the citation still passed the only check it had
    # (`1 <= n <= EOF`). Measured at the head that re-anchored it: #6744's `max-parallel` comments
    # shifted the list to `:4578`, i.e. 137 lines past the citation, and nothing red.
    #
    # Pinned by SHAPE, not by contents: the assertion requires the citation to land on the
    # aggregate's own `needs:` LIST, so extending or reordering that list (a workflow change, not a
    # doc change) does not red this — while an offset-shifted number does, which is the whole point.
    m = re.search(r"required aggregate's `needs:` \(`python-ci\.yml:(\d+)`\)", runbook)
    assert m is not None, (
        "the runbook no longer cites the required aggregate's `needs:` by line — re-anchor this pin "
        "rather than deleting it"
    )
    n = int(m.group(1))
    assert at(".github/workflows/python-ci.yml", n).lstrip().startswith("needs: ["), (
        f"the runbook cites python-ci.yml:{n} as the required aggregate's `needs:`, but that line "
        f"is {at('.github/workflows/python-ci.yml', n)!r}"
    )

    # The provisioner invocation — a ref into a file THIS PR edits, and one the first pass missed.
    # `tools/runner_autoscale.py` gained ~96 lines above it, so the number that was correct on
    # `main` (`:965`, the installer invocation) landed on a systemd unit-name f-string here and
    # still passed the only check it had (`1 <= n <= EOF`). Pinned by SENTENCE, like the four
    # above, so a sibling-bullet ref drifts red instead of passing a range check.
    m = re.search(r"`tools/runner_autoscale\.py:(\d+)` invokes the installer", runbook)
    assert m is not None, (
        "the runbook no longer cites `tools/runner_autoscale.py:<line>` for the installer "
        "invocation — re-anchor this pin rather than deleting it"
    )
    n = int(m.group(1))
    assert '"--count", str(target_count), "--fallback", "auto"' in at(
        "tools/runner_autoscale.py", n
    ), (
        f"the runbook cites tools/runner_autoscale.py:{n} as the installer invocation, but that "
        f"line is {at('tools/runner_autoscale.py', n)!r}"
    )

    # ── The SECOND runbook, which this pin never read (#6744) ───────────────────────────────────
    # `docs/ops/batch-integration.md` cites `python-ci.yml` by line twice, for the two sentences
    # below. The pair was ALREADY offset-shifted by ~6 lines on the `main` it was written against,
    # and #6744's insert into the `test` job's `strategy` block (plus two smaller ones further down)
    # moved both anchors again — so the two numbers then landed on unrelated comments, and NOTHING
    # red, because the only cross-file-ref gate in the repo read `ci-runner-x64.md` alone.
    # ⚠ No line number is restated in this note: every pair it has carried went stale on the next
    # merge, which is the whole point. The pin reads the citation from the FILE and resolves it
    # against the workflow, so a fixer re-anchoring should trust the red, not this note.
    # Both sentences are load-bearing there: the first carries the "ARM64 VMs resolve
    # `ubuntu-latest` to a ~2x slower class" premise, the second the "killed the canary at its 27m
    # shard watchdog" measurement the section argues a fold-routing decision on. ⛔ The BUDGET is
    # DERIVED, not fixed (`shard_watchdog_minutes()` builds `matrix.watchdog_minutes` from the
    # shard's packed estimate), so the pin reads BOTH numbers out of the cited workflow line rather
    # than restating one here. The revision before this one hard-coded "32m12s of a 30m budget" — a
    # 30m budget no artifact carries: job 123849604825 (run 40986603502) logs `WATCHDOG: pytest
    # killed after 27m`, and the 32m12s is the JOB wall, not the watchdog. A pin that states a
    # number the cited line does not is the drift this pin exists to catch, one level up.
    #
    # Pinned by SENTENCE, like the refs above, so an offset-shifted number reds here instead of
    # passing the `1 <= n <= EOF` range check that let it ship.
    # Mutation: revert either number to its pre-#6744 value -> RED naming the line it actually hit.
    batch = (REPO_ROOT / "docs" / "ops" / "batch-integration.md").read_text()

    m = re.search(
        r"resolve `ubuntu-latest` to a \*\*~2\u00d7 slower\*\* class \(`python-ci\.yml:(\d+)`\)", batch
    )
    assert m is not None, (
        "batch-integration.md no longer cites `python-ci.yml:<line>` for the ARM64 ~2x-slower "
        "class — re-anchor this pin rather than deleting it"
    )
    n = int(m.group(1))
    assert "~2x slower class" in at(".github/workflows/python-ci.yml", n), (
        f"batch-integration.md cites python-ci.yml:{n} for the ARM64 ~2x-slower class, but that "
        f"line is {at('.github/workflows/python-ci.yml', n)!r}"
    )

    m = re.search(
        r"killed the canary at its \*\*(\d+)m shard watchdog\*\*, a 32m12s job wall "
        r"\(`python-ci\.yml:(\d+)`\)",
        batch,
    )
    assert m is not None, (
        "batch-integration.md no longer cites `python-ci.yml:<line>` for the canary killed at its "
        "shard watchdog — re-anchor this pin rather than deleting it"
    )
    budget_min, n = m.group(1), int(m.group(2))
    cited = at(".github/workflows/python-ci.yml", n)
    assert f"watchdog fired at {budget_min}m" in cited, (
        f"batch-integration.md cites python-ci.yml:{n} quoting a {budget_min}m watchdog, but that "
        f"line is {cited!r}"
    )
    assert "32m12s" in cited, (
        f"batch-integration.md cites python-ci.yml:{n} for the 32m12s job wall, but that line is "
        f"{cited!r}"
    )

    # ── The TWO CITING FILES this pin never read (#11032 review) ───────────────────────────────
    # `.github/workflows/ci.yml` and `.github/actionlint.yaml` both cite the same refusal
    # paragraph, and neither file is read by any gate — the identical "no gate reads it, so it drifts
    # green" hole that put `batch-integration.md` in this pin one round earlier. When that citation
    # was written the number landed on the `Do NOT change it back` prohibition, ~30 lines past the
    # paragraph's OPENER that the checker requires — written from a remembered offset, not derived —
    # and every insert above it since has moved it further. Both sentences are load-bearing:
    # the `ci.yml` one is why the #10237 canary exists at all (the required legs CANNOT be routed to
    # the pool), and the `actionlint.yaml` one is the only record of why declaring a label is not a way
    # to make a required leg schedulable.
    #
    # Mutation: revert either number to its pre-#6744 value -> RED naming the line it actually hit.
    # No line number is restated in this note on purpose: the two it used to carry had ALREADY moved
    # when this revision was written (the earlier `ci.yml` spelling now lands on a DIFFERENT step's
    # definition, not on the #10237 canary comment that carries the cite), so a restated address here
    # would be the same drift one level up. The checker below resolves the citation from the FILE and
    # compares it to the sentence — trust the red, not this prose.
    workflow_lines = (REPO_ROOT / ".github" / "workflows" / "python-ci.yml").read_text().splitlines()
    for rel in _REFUSAL_CITATION_SITES:
        text = (REPO_ROOT / rel).read_text()
        assert re.search(r"python-ci\.yml:\d+", text), (
            f"{rel} no longer cites `python-ci.yml:<line>` for the `test-slow` refusal — re-anchor "
            "this pin rather than deleting it"
        )
        problems = _refusal_citation_problems(text, workflow_lines)
        assert not problems, f"{rel} sends the reader past the sentence it means: " + "; ".join(problems)

    # Non-vacuity, executable: the SAME checker must reject the pre-fix citation, so a pass on the
    # real files cannot be it matching nothing. `:1891` is one of the numbers those two files
    # carried before this round corrected them; the control only needs it to NOT be the opener.
    assert _refusal_citation_problems(
        "The required legs CANNOT be routed here: `python-ci.yml:1891` — refused.", workflow_lines
    ), "the checker no longer sees the pre-#6744 citation it exists for — it would pass the drift"

    # ── The DE-NUMBERED pointer: prose instead of a number, and it must still RESOLVE ─────────────
    # `ci.yml` used to carry `python-ci.yml:4234-4244` for the `#11057 review P2` note — the head of
    # the sentence above it. The number was wrong when written (it landed on
    # `- uses: actions/checkout@v4`) and the arm above CANNOT express a second citation target: its
    # only anchor is the refusal paragraph's opener, so every `python-ci.yml:<n>` in these files must
    # be that line. Deleting the number was the only way to green the arm — and it deleted the last
    # GRADED pointer to that note (measured at `158ac4115e`: two graded cites in `ci.yml` -> one).
    # ⛔ The register below is what keeps a prose pointer from being the weaker option: it resolves
    # the marker and the construct the sentence attributes to it, so the claim is CHECKED instead of
    # merely reworded. Mutation: reword the note in python-ci.yml, or flip ITS OWN checkout back to
    # `fetch-depth: 1` -> RED naming the note's own line.
    for rel, marker, declaration in _DE_NUMBERED_CITE_MARKERS:
        text = (REPO_ROOT / rel).read_text()
        problems = _de_numbered_cite_problems(text, workflow_lines, ((rel, marker, declaration),))
        assert not problems, (
            f"{rel}'s de-numbered pointer to `python-ci.yml` does not resolve: " + "; ".join(problems)
        )
        # ── COMPLETENESS, the reverse direction: a pointer this file GAINS must join the register ──
        # Same hole the wall-clock doc's `_unregistered_wall_clock_citations` closes: the loop above
        # only resolves REGISTERED pointers, so a new prose pointer is an unchecked claim. Scoped to
        # the pointer SHAPE, not to every `python-ci.yml` mention — `ci.yml` names the file 17 times
        # and fifteen of those are prose references or a `uses:` caller, not citations.
        unregistered = _unregistered_de_numbered_pointers(text, ((rel, marker, declaration),))
        assert not unregistered, (
            f"{rel} carries a de-numbered pointer {unregistered} that no register entry covers. "
            "Add it to `_DE_NUMBERED_CITE_MARKERS` — a prose pointer outside the register is an "
            "unchecked claim, which is the state the deleted line number was criticised for."
        )

    # Non-vacuity, executable, every branch — a green on the real files must not be this checker
    # matching nothing. Each mutant is applied to ONE variable (the citing text, or ONE line of the
    # workflow), never to the whole workflow: a file-wide replace would prove "some declaration
    # exists", never "the CITED step's", and would be blind to the exact false pass it must catch.
    for _rel, _marker, _declaration in _DE_NUMBERED_CITE_MARKERS:
        _citing = (REPO_ROOT / _rel).read_text()
        _entry = ((_rel, _marker, _declaration),)
        assert _de_numbered_cite_problems(
            _citing.replace(_marker, "_11057 review P2_"), workflow_lines, _entry
        ), "the de-numbered pin no longer sees a citing file that stopped naming the marker"
        # The POINTER'S OWN SENTENCE, not the file and not its 20-line comment block: the block also
        # says "… This job checks out at `fetch-depth: 0`", the same VALUE for a DIFFERENT subject,
        # so a block-wide replace reds for the wrong reason and a block-wide CHECK stays green over
        # the clause rewritten to the opposite claim (which is how this control was cycle-3 wrong).
        # ⛔ MUTATED IN PLACE, with the split's separators CAPTURED: re-joining bare pieces strips the
        # `          # ` prefixes that sit inside the separators, which de-comments the paragraph and
        # shrinks the comment block — the mutant then red-ed for THAT reason, and a revert to the
        # block-scoped check left this control green. A control has to corrupt the claim, nothing else.
        _lines = _citing.splitlines()
        _pointer_at = next(
            i for i, line in enumerate(_lines) if re.search(_DE_NUMBERED_POINTER_RE, line)
        )
        _lo, _hi = _comment_block(_lines, _pointer_at)
        _block = "\n".join(_lines[_lo:_hi])
        _segments = _SENTENCE_SPLIT_RE.split(_block)
        _separators = _SENTENCE_SPLIT_RE.findall(_block)
        _piece_at = next(
            k for k, piece in enumerate(_segments) if re.search(_DE_NUMBERED_POINTER_RE, piece)
        )
        _segments[_piece_at] = _segments[_piece_at].replace(_declaration, "fetch-depth: 1")
        _mutated_block = "".join(
            piece + (_separators[k] if k < len(_separators) else "")
            for k, piece in enumerate(_segments)
        )
        assert len(_mutated_block.splitlines()) == _hi - _lo, (
            "the sentence mutant changed the block's line count — it is no longer corrupting only "
            "the claim, so a red would prove nothing about the sentence scope"
        )
        _mutated = _lines[:_lo] + _mutated_block.splitlines() + _lines[_hi:]
        assert _de_numbered_cite_problems("\n".join(_mutated), workflow_lines, _entry), (
            "the de-numbered pin no longer sees its OWN sentence rewritten to make the OPPOSITE "
            "claim — it would grade a claim the sentence no longer makes"
        )
        # …and the mutation corrupts ONLY the cited claim: the block STILL states `fetch-depth:` for
        # the other subject, so the red above is the sentence scope doing its work, not the paragraph
        # losing the key wholesale.
        # ⚠ What this control does NOT claim: that widening the check to the BLOCK quietly passes. It
        # does not — the block carries BOTH values (`… its default `fetch-depth: 1`` and `… This job
        # checks out at `fetch-depth: 0``), so a block-scoped version reds on the REAL file through
        # the two-values branch, i.e. the register loop's first assertion. That is why the scope
        # assertion here is `count(…) > 1` on BOTH sides rather than "the block contains the
        # declaration": the latter is true of the mutant for a reason that has nothing to do with
        # scope (the single-piece replace leaves the other sentence's occurrence in place), so it
        # could not fail if the scope regressed.
        assert _block.count("fetch-depth:") > 1, (
            "the pointer's comment block no longer states `fetch-depth:` for more than one subject — "
            "the reason this claim check is SENTENCE-scoped is gone, so re-derive the scope instead "
            "of keeping this control"
        )
        assert _mutated_block.count("fetch-depth:") > 1, (
            "the sentence mutant stripped every `fetch-depth:` from the block, so a block-scoped "
            "check would red for the wrong reason and this control would not isolate the scope"
        )
        assert _de_numbered_cite_problems(
            _citing, [line.replace(_marker, "_11057 review P2_") for line in workflow_lines], _entry
        ), "the de-numbered pin no longer sees a python-ci.yml that reworded the note"
        _decl_at = _cited_declaration_index(workflow_lines, _marker, _declaration)
        assert _decl_at is not None, (
            "the pin's own locator no longer finds the cited checkout's declaration — the mutants "
            "below would then mutate a line nothing reads"
        )
        _shallow = list(workflow_lines)
        _shallow[_decl_at] = _shallow[_decl_at].replace(_declaration, "fetch-depth: 1")
        assert _de_numbered_cite_problems(_citing, _shallow, _entry), (
            "the de-numbered pin no longer sees THE CITED checkout back on a shallow fetch — that "
            "is the claim the sentence makes, and it would report green without measuring it"
        )
        # A SECOND line carrying the marker makes "which occurrence does the sentence cite?"
        # unanswerable, and excusing either occurrence turns a rotted citation GREEN — so the pin
        # fails closed on ambiguity rather than picking one.
        _duplicated = list(workflow_lines)
        _first_note = next(i for i, line in enumerate(_duplicated) if _marker in line)
        _duplicated.insert(_first_note + 1, f"{' ' * 10}# {_marker}")
        assert _de_numbered_cite_problems(_citing, _duplicated, _entry), (
            "the de-numbered pin no longer refuses an AMBIGUOUS marker — with two occurrences it "
            "could excuse the one that rotted"
        )
        # ── The two shapes cycle 3 fixed WITHOUT a control: reverting either left the suite green.
        # (a) `_declaration_re` must accept the values this repo actually writes — a trailing comment
        # (the `changes` checkout's is `fetch-depth: 0   # PR base SHA …`) and a quoted `'0'`.
        # reds a correct depth-0 checkout.
        _decl_indent = " " * (len(workflow_lines[_decl_at]) - len(workflow_lines[_decl_at].lstrip()))
        for _decorated in (
            f"{_declaration}   # PR base SHA must be present for the diff",
            _declaration.replace("0", "'0'"),
        ):
            _accepting = list(workflow_lines)
            _accepting[_decl_at] = f"{_decl_indent}{_decorated}"
            assert not _de_numbered_cite_problems(_citing, _accepting, _entry), (
                f"a correctly-declared depth-0 checkout written as `{_decorated}` now REDS — the "
                "declaration match is stricter than the values this repo writes"
            )
        # (b) The declaration search must be bounded to the `with:` MAPPING. Unbounded, a sibling
        # `env:` child satisfies it and the checkout it names can be shallow — the exact false PASS
        # cycle 3 closed.
        _sibling_env = [
            "      - uses: actions/checkout@v4",
            "        with:",
            "          path: checkout-dir",
            "        env:",
            f"          {_declaration}",
            f"        # {_marker}",
        ]
        assert _de_numbered_cite_problems(_citing, _sibling_env, _entry), (
            "the declaration search is no longer bounded to the `with:` mapping — a sibling `env:` "
            "key satisfies it, so a checkout cited for depth 0 can be shallow"
        )
        # (c) TWO pointers in ONE punctuation piece: the register's marker is its only identity, so
        # the second pointer is registered nothing. Without this branch that shape is GREEN and the
        # completeness arm sees nothing (both pointers sit in a block that names the marker).
        _two_pointers = [
            "# The required legs CANNOT be routed here: `python-ci.yml:2160` — refused.",
            "# `" + _declaration + "` is the same call; #9075 review r6 P1 made it too. The"
            " `python-ci.yml`'s own checkout step,",
            f"# and `python-ci.yml`'s own note, the one the {_marker} marker names.",
        ]
        assert any(
            "more than one de-numbered pointer" in problem
            for problem in _de_numbered_cite_problems("\n".join(_two_pointers), workflow_lines, _entry)
        ), (
            "the pin no longer refuses TWO de-numbered pointers in one comment block — the "
            "register's marker cannot say which of them it covers"
        )
        # …and nothing else catches that shape: the block names the marker, so the completeness arm
        # is silent on it. That is why the branch (and this message) has to exist.
        assert _unregistered_de_numbered_pointers("\n".join(_two_pointers), _entry) == [], (
            "the completeness arm unexpectedly covers the double-pointer shape — the register branch "
            "above is then redundant, or the check is no longer the one this control exercises"
        )
        # …and a second pointer in a SEPARATE block, naming the SAME marker, must red TOO. Grading
        # `pointers[0]` graded one pointer per file however many it carried, so this shape stayed
        # green — and rotted the FIRST pointer's cited clause to the opposite depth behind it. The
        # entry must be resolvable by the MARKER its sentence names, not by position in the file.
        _separate = [
            *_lines,
            "",
            "    # Another paragraph, added later, about the same note.",
            f"    # `python-ci.yml`'s own checkout step, the one the {_marker} marker names, and",
            f"    # it states `{_declaration}`.",
        ]
        assert any(
            "is named by 2 de-numbered pointers" in problem
            for problem in _de_numbered_cite_problems("\n".join(_separate), workflow_lines, _entry)
        ), (
            "a SECOND de-numbered pointer naming the same marker in another comment block is "
            "accepted — the entry is then graded against whichever pointer the file lists first, and "
            "a rewrite of the other one's cited clause reads green"
        )
        # …and again with that second pointer WRAPPED across two `#` lines. Building the candidate
        # set from line-wise regex hits made this shape invisible while the completeness arm excused
        # the block (its prose names the covered marker) — MEASURED: the unwrapped second pointer
        # reds, the wrapped one left BOTH arms green. Candidates come from `_comment_runs` +
        # wrap-normalised prose, and the sentences are split from that prose, so both shapes red here.
        _separate_wrapped = [
            *_lines,
            "",
            "    # Another paragraph, added later, about the same note.",
            "    # `python-ci.yml`'s own",
            f"    # checkout step — the one the {_marker} note names, stating `{_declaration}`.",
        ]
        assert any(
            "is named by 2 de-numbered pointers" in problem
            for problem in _de_numbered_cite_problems(
                "\n".join(_separate_wrapped), workflow_lines, _entry
            )
        ), (
            "a WRAPPED second de-numbered pointer naming the same marker in another comment block "
            "is accepted — the candidate set is built from line-wise hits, so a reflow hides it"
        )
        # (d) The completeness arm's coverage must be STRUCTURAL (the pointer's own comment block),
        # not a proximity window: `#`-only lines between the marker and the pointer are what a rewrap
        # of that paragraph produces, and a ±N-line window reds the REGISTERED pointer once the rewrap
        # is N lines wide — with a remedy (add a register entry) that is already applied. Measured at
        # N=1 and N=5 below, with the rewrap grown to match each: the WINDOW'S WIDTH and the REWRAP'S
        # WIDTH are different quantities, so a control that inserts one line and then talks about ±5
        # tests neither the shape it names nor the arm it claims to.
        _rewrapped = _lines[:]
        _rewrapped.insert(_pointer_at, " " * 10 + "#")
        assert _unregistered_de_numbered_pointers("\n".join(_rewrapped), _entry) == [], (
            "a rewrap between the marker and the pointer makes the completeness arm call the "
            "REGISTERED pointer unregistered — a false RED with no correct operator action"
        )
        # (g) A NEWLY written pointer WRAPPED across two `#` lines is still a pointer. This arm used
        # to scan LINE-BY-LINE, and a per-line scan cannot join `own` / `checkout step` — MEASURED on
        # that arm: `[]`, so an unregistered prose claim was added with every gate green (the
        # cycle-6 residuals named it; `_comment_prose` closes it). The first assertion is what makes
        # this control DISCRIMINATE: no single line carries the pointer, so a revert to the per-line
        # scan cannot leave this green.
        _wrapped_pointer = [
            "# The required legs CANNOT be routed here: `python-ci.yml:2160` — refused.",
            "# See `python-ci.yml`'s own",
            "# checkout step for the same rule.",
        ]
        assert not any(
            re.search(_DE_NUMBERED_POINTER_RE, wrapped_line) for wrapped_line in _wrapped_pointer
        ), "control (g) is vacuous — one line carries the whole pointer, so a per-line scan sees it"
        assert _unregistered_de_numbered_pointers("\n".join(_wrapped_pointer), _entry), (
            "a pointer WRAPPED across two comment lines is invisible to the completeness arm — "
            "a NEWLY written unregistered prose claim would then pass with every gate green"
        )
        # (h) …and the REGISTER arm's ambiguity branch has the same blind spot, one block over: a
        # WRAPPED second pointer inside a block that already names the marker is silent to the
        # completeness arm BY DESIGN (coverage is per block), so a line-wise count would excuse the
        # duplicate entirely — the fail-open shape cycle 3 closed for the unwrapped case.
        _wrapped_duplicate = _lines[:]
        _wrapped_duplicate[_pointer_at] = (
            _wrapped_duplicate[_pointer_at] + " See `python-ci.yml`'s own"
        )
        _wrapped_duplicate.insert(_pointer_at + 1, " " * 10 + "# note for the same rule.")
        # The mutant is vacuous unless the SECOND pointer is itself invisible line-by-line: the
        # line-wise total must still be ONE (the registered one), while the prose total is two.
        assert sum(
            len(re.findall(_DE_NUMBERED_POINTER_RE, wrapped_line))
            for wrapped_line in _wrapped_duplicate
        ) == 1, (
            "control (h) is vacuous — the second pointer is not wrapped, so a line-wise count sees "
            "both and the ambiguity branch is not the one under test"
        )
        assert any(
            "more than one de-numbered pointer" in problem
            for problem in _de_numbered_cite_problems(
                "\n".join(_wrapped_duplicate), workflow_lines, _entry
            )
        ), (
            "a WRAPPED second pointer in a covered block is excused — the register's marker cannot "
            "say which pointer it covers when only a line-wise count is taken"
        )
        # …and the claim above is about a WINDOW, so the window is what this control runs. A prose
        # note that says "±N" while the control only exercises N=1 is the defect the cycle-6 review
        # measured: mutate the arm back to ±5 and the module stayed green. Both widths are run here,
        # against a re-implementation of the windowed arm, so the sentence is true of what is tested.
        def _windowed_unregistered(
            near: int, text_lines: list[str], covered: frozenset[str]
        ) -> list[tuple[int, str]]:
            _covered = covered
            _wl = text_lines
            _out: list[tuple[int, str]] = []
            for _i, _line in enumerate(_wl):
                _m = re.search(_DE_NUMBERED_POINTER_RE, _line)
                if _m is None:
                    continue
                _near = "\n".join(_wl[max(0, _i - near): _i + near + 1])
                if not any(mk in _near for mk in _covered):
                    _out.append((_i + 1, _m.group(0)))
            return _out

        for _gap in (1, 5):
            _gapped = _lines[:]
            for _j in range(_gap):
                _gapped.insert(_pointer_at, " " * 10 + "#")
            assert _unregistered_de_numbered_pointers("\n".join(_gapped), _entry) == [], (
                f"a {_gap}-line rewrap makes the STRUCTURAL completeness arm call the REGISTERED "
                "pointer unregistered — that arm is not structural after all"
            )
            assert _windowed_unregistered(
                _gap, _gapped, frozenset(mk for _r, mk, _d in _entry)
            ), (
                f"a ±{_gap}-line proximity window does NOT red the REGISTERED pointer after a "
                f"{_gap}-line rewrap — the window's width and the rewrap's width are not the same "
                "quantity, so this control must grow the rewrap with the window"
            )
        # (e) The abbreviation list in `_SENTENCE_SPLIT_RE`: `e.g.` inside the cited clause must not
        # cut the sentence before the depth it states. Remove the lookbehinds and this REDS with a
        # message that is untrue ("no longer states the claim").
        _eg = _lines[:]
        _eg[_pointer_at] = _eg[_pointer_at].replace("checkout step,", "checkout step, e.g. the one,")
        assert not _de_numbered_cite_problems("\n".join(_eg), workflow_lines, _entry), (
            "an `e.g.` inside the cited clause cuts the sentence before the depth it states — the "
            "abbreviation lookbehinds in `_SENTENCE_SPLIT_RE` are gone or no longer cover it"
        )
        # (f) The punctuation-INDEPENDENT contradiction check: rewriting the cited clause's terminal
        # `;` as a comma MERGES the next sentence — same key, DIFFERENT subject, different value — and
        # a substring test then reads the wrong subject's value as the cited one.
        _merged = _lines[:]
        _merged[_pointer_at + 1] = (
            "          # `fetch-depth: 1` — #9075 review r6 P1 made the same call, and this job"
        )
        assert any(
            "more than one value" in problem
            for problem in _de_numbered_cite_problems("\n".join(_merged), workflow_lines, _entry)
        ), (
            "a comma-merged following sentence carrying a DIFFERENT value for the same key is "
            "accepted — the contradiction check is what keeps the cited note's depth unambiguous"
        )
    # …and the completeness arm's own non-vacuity: emptied of its register it must SEE the pointer
    # (so a green is not it matching nothing), and with the register restored it must see NONE.
    _rel, _marker, _declaration = _DE_NUMBERED_CITE_MARKERS[0]
    _citing = (REPO_ROOT / _rel).read_text()
    _seen = _unregistered_de_numbered_pointers(_citing, ())
    assert len(_seen) == 1 and _seen[0][1].endswith("checkout step"), (
        "the completeness arm does not see the registered pointer once the register is emptied — "
        f"it would stay green over an unregistered one, which is the hole it exists to close ({_seen})"
    )
    assert _unregistered_de_numbered_pointers(_citing) == [], (
        "the completeness arm still flags the REGISTERED pointer — its green on the real file would "
        "then be a coincidence of the window size, not the register"
    )

    # ── `docs/ops/ci-wall-clock.md` — the SAME hole, in the file #6744 grew most ───────────────
    # This doc cites `python-ci.yml:<n>` for its cost arguments (the postgres-extra install row,
    # the falkor/torch install row, the save-arm note, the arm-1 cache-key row, plus the cache steps
    # #11273 added — all in §2; named by row rather than by section, see the note on
    # `_WALL_CLOCK_CITATION_ANCHORS`). ⛔ NOT ONE of the original four was correct in the commit that
    # wrote it, so "they drifted" is the wrong diagnosis:
    # in `cd2835e59` the postgres row's `:4312` was 43 lines above the install (`:4355`), the falkor
    # row's `:2734-2739` 21 above `install-cpu-torch` (`:2755`), and the arm-1 row's `:4304-4306`
    # pointed at the `test-record-postgres:` JOB HEADER, 43 lines above its cache step (`:4347`); in
    # `fea87bf88e` the save-arm note's `:3015` was 21 above `cache: pip` (`:3036`). All four were
    # carried over from an earlier head instead of derived — a citation written from a remembered
    # measurement is stale on arrival — and they drifted further before anything read them. That is
    # why the pin resolves the line instead of trusting the number. `_REFUSAL_CITATION_SITES` above
    # cannot cover them, because its anchor is the `test-slow` cost paragraph's opener and these cite
    # other steps.
    # Nothing read this file either, so its drift shipped green exactly like ci.yml's and
    # actionlint.yaml's did. Pinned by SENTENCE inside the cited range, so a number that lands
    # elsewhere reds here.
    wall_clock = (REPO_ROOT / "docs" / "ops" / "ci-wall-clock.md").read_text()
    for citation, anchors in _WALL_CLOCK_CITATION_ANCHORS:
        assert citation in wall_clock, (
            f"ci-wall-clock.md no longer cites `{citation}` — re-anchor this pin rather than "
            "deleting it, so the sentence it points at stays checkable"
        )
        lo, _, hi = citation.split(":", 1)[1].partition("-")
        span = workflow_lines[int(lo) - 1: int(hi or lo)]
        for anchor in anchors:
            assert any(anchor in line for line in span), (
                f"ci-wall-clock.md cites `{citation}` for {anchor!r}, and that text is not in "
                f"python-ci.yml:{lo}-{hi or lo} (which reads {span[0].strip()!r} …)"
            )
    # Non-vacuity, executable: the checker must reject the three citations this round corrected, so
    # a pass on the real file cannot be it matching nothing — each of those numbers is what the doc
    # carried before. ⛔ The property the control needs is only that a stale number does NOT land on
    # any anchored line; do not restate what it DOES land on, because that changes with every
    # insert above the step (⛔ and do not name a register SIZE here — a count in prose re-stales
    # exactly like the citations this test exists to catch, round-3 review P3).
    for stale in _WALL_CLOCK_STALE_CITATIONS:
        lo, _, hi = stale.split(":", 1)[1].partition("-")
        assert not any(
            anchor in line
            for line in workflow_lines[int(lo) - 1: int(hi or lo)]
            for _, anchors in _WALL_CLOCK_CITATION_ANCHORS
            for anchor in anchors
        ), f"the stale citation `{stale}` still resolves — the non-vacuity control is matching nothing"

    # ── COMPLETENESS: a citation the doc GAINS must join the register (#11273 review, P1) ──────
    # The loop above is one-directional — it resolves each REGISTERED citation — so a
    # `python-ci.yml:<n>` this doc newly quotes used to be an unchecked claim that reds nothing.
    # That is not hypothetical: the PR whose whole purpose was correcting stale citations ADDED
    # three (the falkor restore-only pip step, and the HF-cache POSTs on falkor and the carve-out)
    # and left every arm green, while the register stayed at its old size. So the register is
    # asserted COMPLETE over the doc, not merely consistent with it.
    unregistered = _unregistered_wall_clock_citations(wall_clock)
    assert not unregistered, (
        f"ci-wall-clock.md cites {sorted(unregistered)}, which `_WALL_CLOCK_CITATION_ANCHORS` does "
        "not pin. An unregistered citation is an unchecked claim: a later insert above the step it "
        "names re-stales it silently and not one arm below reds. Add the span — anchored on `path:` "
        "as well as `uses:`, never a bare `uses:` line — to the tuple, and cite that exact span in "
        "the doc.")
    # Non-vacuity, executable: remove ONE register entry and the arm must name exactly that
    # citation, so a green on the real file cannot be this arm matching nothing.
    dropped = _WALL_CLOCK_CITATION_ANCHORS[-1][0]
    without = tuple(a for a in _WALL_CLOCK_CITATION_ANCHORS if a[0] != dropped)
    assert _unregistered_wall_clock_citations(wall_clock, without) == {dropped}, (
        f"the completeness arm does not see `{dropped}` once its register entry is removed — it "
        "would stay green on an unregistered citation, which is the hole it exists to close")

    # ── the BARE-handle spelling the completeness arm cannot see (#11273 round-3 review, P2) ───
    # `_unregistered_wall_clock_citations` matches `python-ci.yml:<n>` only, so the P2 this round
    # fixed — `test-track-b`'s save arm written as a bare `` `:226` `` — was reachable AGAIN with
    # every arm green: measured by the reviewer, restoring that line verbatim left this test at
    # `1 passed`. The register can never pin a handle it cannot see, so pin the SHAPE.
    bare = re.search(_WALL_CLOCK_BARE_HANDLE_RE, wall_clock)
    assert bare is None, (
        f"ci-wall-clock.md carries the bare handle {bare.group(0)!r} at offset {bare.start()}. "
        "By this doc's own convention an unqualified `:NNN` resolves to `python-ci.yml:<NNN>`, and "
        "the register cannot pin it — write `python-ci.yml:<NNN>` (or a registered span) instead.")
    # Non-vacuity, executable: the pin must see the EXACT spelling the P2 was written in, so a
    # green on the real file cannot be this arm matching nothing.
    assert re.search(_WALL_CLOCK_BARE_HANDLE_RE, "`test-track-b`'s save arm at `:226`"), (
        "the bare-handle pin no longer sees `:226` — the spelling #11273's P2 was written in")


# ── 8. the accepted-cost inventory is the MEASURED set, not the remembered one ─────────────────
def test_the_inventory_pattern_carries_every_documented_runs_on_form():
    r"""The counter-guard over the inventory must see every form that can make a file pool-eligible.

    This is the arm that reds when `RUNS_ON_UBUNTU_2404_RE` is narrowed back — it exists because the
    shipped pattern was `["\']?runs-on[\']?`: it OPENED on both quotes and CLOSED on one, so a pin
    added as `"runs-on": ubuntu-24.04` (a spelling YAML resolves to the SAME key, measured with
    PyYAML) left `total` at 9 and
    `test_the_runbook_names_every_leg_the_mitigation_makes_pool_eligible` green — the exact
    stale-inventory failure `finding-provenance.yml` produced for a whole review round, one spelling
    over. The same one-instance-over reasoning applies to the VALUE forms: a `runs-on` block
    sequence or a `{group: …, labels: […]}` mapping is equally servable by the mitigation, and a
    count that sees only the plain scalar omits that file from the accepted-cost list just as
    silently.

    The `labels:` KEY inside a mapping is the same rule one level in, and it outlived the `runs-on:`
    half by a round: the extractor's `keyis()` reads `"labels":` / `'labels':` / `labels :`, so a
    pin written `{group: x, "labels": [ubuntu-24.04]}` was verdict-able at rc 5 while a guard
    matching only `\blabels:` counted nothing and left the inventory green. The block-MAPPING value
    form (`runs-on:` then `group:` / `labels:` on deeper-indented lines) was the same shape: read by
    the extractor, invisible to the count. Both are positive arms below.

    Mutation: restore the pre-fix pattern (`^    ["\']?runs-on[\']?[ \t]*:[ \t]*ubuntu-24\.04$`) ->
    the double-quoted and explicit-key arms RED, and the block/mapping arms RED too. Narrow the
    `labels:` key back to `\blabels:` -> the quoted-key and spaced-colon arms RED. Restore
    `\bubuntu-24\.04\b` in the flow-mapping arm -> the arm64-in-a-mapping arm RED.
    """
    positive = {
        "plain scalar": "    runs-on: ubuntu-24.04\n",
        "single-quoted key": "    'runs-on': ubuntu-24.04\n",
        "double-quoted key": '    "runs-on": ubuntu-24.04\n',
        "explicit key": "    ? runs-on\n    : ubuntu-24.04\n",
        "block sequence": "    runs-on:\n      - self-hosted-x64\n      - ubuntu-24.04\n",
        "labels mapping": "    runs-on: {group: pi-runner, labels: [self-hosted-x64, ubuntu-24.04]}\n",
        # The same mapping with the `labels:` KEY spelled the other two ways `keyis()` reads. A
        # mapping is what a formatted workflow produces, and the runtime verdicts all three — so a
        # guard that sees only the plain spelling under-counts the very files the mitigation serves.
        "double-quoted labels key": '    runs-on: {group: pi-runner, "labels": [self-hosted-x64, ubuntu-24.04]}\n',
        "single-quoted labels key": "    runs-on: {group: pi-runner, 'labels': [ubuntu-24.04]}\n",
        "spaced labels colon": "    runs-on: {group: pi-runner, labels : [ubuntu-24.04]}\n",
        # The FIFTH value form: a block mapping under `runs-on:`. The extractor reads it (its
        # `keyis(line, "labels")` arm), so the file is pool-eligible and the inventory must see it.
        "block mapping": "    runs-on:\n      group: pi-runner\n      labels: [self-hosted-x64, ubuntu-24.04]\n",
        "block mapping, quoted labels key": '    runs-on:\n      group: pi-runner\n      "labels": [ubuntu-24.04]\n',
        "block mapping, scalar value": "    runs-on:\n      group: pi-runner\n      labels: ubuntu-24.04\n",
    }
    for name, text in positive.items():
        assert re.search(RUNS_ON_UBUNTU_2404_RE, text, re.MULTILINE), (
            f"the inventory's counter-guard cannot see the {name} form, so a pin added that way makes "
            f"its file pool-eligible while the runbook's accepted-cost list stays silent about it — "
            f"widen RUNS_ON_UBUNTU_2404_RE, do not relax this arm: {text!r}"
        )

    # The boundaries that must NOT count, or the guard would red the count on legitimate spellings.
    negative = {
        "the arm64 hosted spelling": "    runs-on: ubuntu-24.04-arm\n",
        "a different version pin": "    runs-on: ubuntu-latest\n",
        "an expression, not a static set": "    runs-on: ${{ matrix.os }}\n",
        "a step-level key (indent 8)": "        runs-on: ubuntu-24.04\n",
        "a mapping without the label": "    runs-on: {group: pi-runner, labels: [self-hosted-x64]}\n",
        "a block without the label": "    runs-on:\n      - self-hosted-x64\n      - ubuntu-latest\n",
        # The `-arm` sibling INSIDE a mapping. `\b` alone matched it (measured), which is the
        # wrong direction of error for an inventory: it invents a leg the mitigation does not serve
        # and the runbook then has to explain a job it never named.
        "the arm64 pin inside a flow mapping": "    runs-on: {group: pi-runner, labels: [ubuntu-24.04-arm]}\n",
        "the arm64 pin inside a block mapping": "    runs-on:\n      group: pi-runner\n      labels: [ubuntu-24.04-arm]\n",
        "a block mapping without the label": "    runs-on:\n      group: pi-runner\n      labels: [self-hosted-x64]\n",
        "an expression in a block mapping": "    runs-on:\n      group: pi-runner\n      labels: ${{ matrix.labels }}\n",
    }
    for name, text in negative.items():
        assert not re.search(RUNS_ON_UBUNTU_2404_RE, text, re.MULTILINE), (
            f"the counter-guard counts {name}, which is not a `ubuntu-24.04` job pin — the inventory "
            f"number would then be wrong in the direction nobody re-checks: {text!r}"
        )

    # ⛔ AND ONE JOB MUST NOT ABSORB THE NEXT ONE'S PIN. The block-mapping arm scans forward to the
    # `labels:` key, so a `runs-on:` block that never names the pin could walk into the FOLLOWING
    # job's block and count it twice — the count is `len(re.findall(...))`, so a double count is a
    # wrong number in the inventory, not a red. Exactly one job here is pinned.
    two_jobs = (
        "    runs-on:\n"
        "      group: pi-runner\n"
        "      labels: [self-hosted-x64]\n"
        "    steps: []\n"
        "  second:\n"
        "    runs-on:\n"
        "      group: pi-runner\n"
        "      labels: [ubuntu-24.04]\n"
    )
    assert len(re.findall(RUNS_ON_UBUNTU_2404_RE, two_jobs, re.MULTILINE)) == 1, (
        "the block-mapping arm counted a nested `runs-on` block more than once (or followed it into "
        "the next job) — the inventory total would then be inflated: "
        f"{re.findall(RUNS_ON_UBUNTU_2404_RE, two_jobs, re.MULTILINE)!r}"
    )
    pinned_then_next = (
        "    runs-on:\n"
        "      group: pi-runner\n"
        "      labels: [ubuntu-24.04]\n"
        "  second:\n"
        "    runs-on: ubuntu-latest\n"
        "  third:\n"
        "    runs-on: {group: pi-runner, labels: [ubuntu-latest]}\n"
    )
    assert len(re.findall(RUNS_ON_UBUNTU_2404_RE, pinned_then_next, re.MULTILINE)) == 1, (
        "the arms double-count a file whose unpinned siblings follow a pinned block mapping: "
        f"{re.findall(RUNS_ON_UBUNTU_2404_RE, pinned_then_next, re.MULTILINE)!r}"
    )


def test_the_runbook_names_every_leg_the_mitigation_makes_pool_eligible():
    """A `runs-on: ubuntu-24.04` job whose file was never told about the mitigation stays invisible.

    Three sites still asserted the premise this change inverts, because the inventory was written
    from memory rather than read off the tree: `python-ci.yml` (`test-slow`, the leg #6897 was
    filed about — *"`ubuntu-24.04` is claimed by NO self-hosted runner"*), the `workflow-lint`
    STEP comment (*"pinned to a HOSTED label … so it has its own egress IP"*, 22 lines under the
    header that says the opposite), and `finding-provenance.yml` (*"a version-pinned label no
    self-hosted runner claims removes the ambiguity"*) — and `finding-provenance` was not named in
    the runbook's accepted-cost list at all, so its two jobs became pool-eligible with nobody
    having recorded the cost.

    So this pins the INVENTORY against the TREE, two ways: every workflow that carries a
    job-level `runs-on: ubuntu-24.04` must be named in the runbook's accepted-cost list, the stated
    job count must be the measured one, and each such file must itself name the mitigation (a file
    whose pin the mitigation makes servable and that never mentions it is the shape that stayed
    false for a whole round of review).

    Mutation: drop the `finding-provenance` bullet -> RED on both arms (the file is pinned twice
    but named nowhere, and its own comment still asserts the reverse).
    """
    wf_dir = REPO_ROOT / ".github" / "workflows"
    # ⛔ THE PATTERN CARRIES EVERY DOCUMENTED FORM OF THE KEY — see `RUNS_ON_UBUNTU_2404_RE`. The
    # single-quoted spelling alone was not enough: it closes on one quote, so a pin added as
    # `"runs-on": ubuntu-24.04` left the count at 9 and this suite green, which is the same
    # blind spot one spelling over from the one the extractor had just been fixed for.
    pinned = {
        path.name: len(
            re.findall(
                RUNS_ON_UBUNTU_2404_RE,
                path.read_text(),
                re.MULTILINE,
            )
        )
        for path in sorted([*wf_dir.glob("*.yml"), *wf_dir.glob("*.yaml")])
    }
    pinned = {name: n for name, n in pinned.items() if n}
    total = sum(pinned.values())
    assert total == 10, (
        "the `runs-on: ubuntu-24.04` job count moved — re-derive the runbook's accepted-cost list "
        f"and this pin together, do not assume {total} is right: {pinned}"
    )

    runbook = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text()
    start = runbook.index("⛔ **The mitigation is label-WIDE")
    section = runbook[start : runbook.index("These are **accepted costs", start)]

    words = {6: "six", 8: "eight", 9: "nine", 10: "ten"}
    assert f"all **{words[total]}**" in section, (
        "the runbook no longer states the measured number of legs the mitigation makes servable, or "
        f"states a different one than the tree has ({total}): {section[:400]!r}"
    )

    for name, n in pinned.items():
        assert name in section, (
            f"{name} pins {n} job(s) to `ubuntu-24.04`, so the mitigation makes {'them' if n > 1 else 'it'} "
            "pool-eligible — but the runbook's accepted-cost list does not name the file, so its cost is "
            "unrecorded. Add a bullet (or re-derive the count) rather than widening this assertion."
        )
        assert "CI_RUNNER_OS_LABEL" in (wf_dir / name).read_text(), (
            f"{name} pins a job to `ubuntu-24.04` and never mentions `CI_RUNNER_OS_LABEL`: its in-file "
            "comment still reads as if the pool cannot answer that label, which is the premise this "
            "mitigation makes FALSE (measured: 7 of 12 runners carry it)"
        )


# A GitHub Actions expression opener, spelled without braces-in-f-string hazards.
_EXPR = "$" + "{{"


def test_the_runbook_inventory_matches_the_tree_and_says_the_read_refuses(tmp_path: Path):
    r"""The `ubuntu-latest` row is a MEASUREMENT, and the page must not sell a read it cannot get.

    Both halves of this pin were false at `f83a7d1c1`, and nothing redded: the branch's own merge
    brought in `#10186`, which replaced one literal `runs-on: ubuntu-latest` with
    `runs-on: ${{ fromJSON(matrix.runner) }}` in `python-ci.yml`. Two consequences, neither
    re-derived against the tree the merge produced:

      1. the inventory was **76** `ubuntu-latest` jobs at that head, not the 77 the page stated then
         (a number this PR added itself);
      2. that one non-static block makes `--status`' `label-coverage` read refuse with `exit 4`
         BEFORE it verdicts any label — so the page's *Verify it* section told the operator to
         confirm the mitigation with a read that prints the header, the refusal, and ZERO
         `<label> = <n> of <m>` rows, while the PR body's transcript showed `rc 0` with two rows.

    The refusal is CORRECT (a partial read is not a coverage verdict, pinned by 3b-ii); what was
    wrong is a page and a verification transcript that assume this tree has no expression block.
    So this pin holds both directions: the numbers must be the measured ones, and the refusal
    paragraph must be present exactly while the tree still HAS a job the extractor cannot read.

    Non-vacuity (measured at `f83a7d1c1`): with the pre-fix doc restored the count arms RED on
    `77 != 76` and the *Verify it* arms RED on a section that never names `python-ci.yml:716`,
    `exit 4`, or the `STATIC label set` refusal; deleting the `fromJSON` block (or making it static)
    reds the last arm, which is the signal to delete the paragraph in the same change.
    """
    # Local import: a module-level one shifts this file's line numbers, and four other files cite
    # `tests/test_ci_runner_x64_install.py:236` by number (pinned by
    # `test_the_label_assertion_other_files_cite_lands_on_it`; the fifth cites the test by symbol).
    import yaml

    wf_dir = REPO_ROOT / ".github" / "workflows"
    counts = {"ubuntu-latest": 0, "ubuntu-24.04": 0}
    unreadable: list[tuple[str, str, object]] = []

    for path in sorted([*wf_dir.glob("*.yml"), *wf_dir.glob("*.yaml")]):
        workflow = yaml.safe_load(path.read_text()) or {}
        for job, body in (workflow.get("jobs") or {}).items():
            if not isinstance(body, dict) or "runs-on" not in body:
                continue
            value = body["runs-on"]
            labels = value.get("labels") if isinstance(value, dict) else value
            if labels is None:  # a `group:` with no `labels:` names no static label — skipped, as
                continue  # the extractor's `group:`-only arm does (it is a report, not a refusal)
            labels = [labels] if isinstance(labels, str) else labels
            if any(_EXPR in str(m) for m in labels):
                unreadable.append((path.name, job, value))
                continue
            for label in labels:
                if label in counts:
                    counts[label] += 1

    assert counts["ubuntu-24.04"] == 10, (
        "the `ubuntu-24.04` job count moved — re-derive the runbook's table with this pin: "
        f"{counts}"
    )
    # Re-derived 2026-12-02 (was 80) with the #14733 pin: `publish-selfhost.yml`'s
    # `build-and-publish` + `smoke` LEFT `ubuntu-latest` for `[self-hosted, self-hosted-x64]` —
    # arch-coupled end to end, since the image they build and run is `platforms: linux/amd64` — so
    # the runbook's row, its `N / M` total and its pre-strip figure moved with it in the same change.
    # Re-derived again 2026-12-05 (78 -> 81) for `#15287`: `security.yml`'s `secrets`,
    # `dependencies` and `dependency-audit` are three checkout-only `ubuntu-latest` jobs, and each
    # contributes ONE pre-strip line against ONE job (bare `runs-on:`, no label-quoting comment) —
    # so the runbook's row (78 -> 81) and its pre-strip `N / M` (89 -> 92) moved by THREE together,
    # the `ubuntu-24.04` axis unmoved. Measured, not assumed: with `security.yml` taken back out of
    # the tree the same probe returns 78 / 89, and "take the file out" is the only edit that can
    # attribute the +3 to this PR rather than to the base.
    # Re-derived again 2026-12-07 (81 -> 82) for `#15475`: `python-ci.yml`'s `ruff` job is ONE
    # checkout-only `ubuntu-latest` job contributing ONE pre-strip line (bare `runs-on:`, no
    # label-quoting comment), so the runbook's row and its pre-strip `N / M` (92 -> 93) moved by
    # ONE together, the `ubuntu-24.04` axis unmoved. Measured, not assumed: the same probe with
    # the `ruff` job taken back out of the tree returns 81 / 92.
    assert counts["ubuntu-latest"] == 82, (
        "the `ubuntu-latest` job count moved (the runbook states it as a dated measurement, and "
        "this arm is what makes 'dated' honest) — re-derive the table and this number together, do "
        f"not assume {counts['ubuntu-latest']} is right: {counts}"
    )

    runbook = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text()

    row = re.search(r"^\| `ubuntu-latest` \| (\d+) \|", runbook, re.MULTILINE)
    assert row is not None, (
        "the runbook no longer carries an `ubuntu-latest` count row — re-anchor this pin rather "
        "than deleting it"
    )
    assert int(row.group(1)) == counts["ubuntu-latest"], (
        f"the runbook's `ubuntu-latest` row says {row.group(1)}, the tree has "
        f"{counts['ubuntu-latest']} jobs whose `runs-on:` names that single label"
    )

    stated = re.search(r"count each job's `runs-on`\): \*\*(\d+) / (\d+)\*\*", runbook)
    assert stated is not None, (
        "the runbook no longer states its re-measured `N / M` total — re-anchor this pin rather "
        "than deleting it"
    )
    assert (int(stated.group(1)), int(stated.group(2))) == (
        counts["ubuntu-latest"],
        counts["ubuntu-24.04"],
    ), (
        f"the runbook states {stated.group(1)} / {stated.group(2)}, the tree measures "
        f"{counts['ubuntu-latest']} / {counts['ubuntu-24.04']}"
    )

    # ⛔ AND THE REFUSAL PARAGRAPH IS TRUE ONLY WHILE THE TREE HAS A BLOCK IT CANNOT READ. The
    # extractor's own arm (3b-ii) is what makes it correct; this is the RUNBOOK side, which is
    # where an operator learns that the ``<label> = <n> of <m>`` transcript does not exist here.
    assert unreadable, (
        "no workflow names a non-static `runs-on:` any more, so this tree's `--status` DOES report "
        "coverage rows — the runbook's 'on THIS tree that read refuses' paragraph is now false and "
        "must be deleted in the same change as this assertion: "
        f"{(REPO_ROOT / 'docs' / 'ops' / 'ci-runner-x64.md')}"
    )
    start = runbook.index("**Verify it \u2014 do not assume it.**")
    section = runbook[start : runbook.index("The EXIT is decided per CLASS", start)]
    for rel, job, value in unreadable:
        needle = f"{rel}:{_line_of(REPO_ROOT / '.github' / 'workflows' / rel, f'runs-on: {value}')}"
        assert needle in section, (
            f"`{rel}::{job}` names `runs-on: {value}`, so `--status` refuses on THIS tree — but the "
            f"runbook's *Verify it* section never cites `{needle}`. A page that tells the operator "
            "to verify with a read that returns no verdict, and does not say so, sends them to a "
            "transcript that cannot exist here."
        )
    assert "`exit 4`" in section and "STATIC label set" in section, (
        "the *Verify it* section no longer states that this tree's coverage read REFUSES with exit "
        f"4 (and why) — an operator reads it as a broken instrument: {section[-600:]!r}"
    )

    # ── behaviour, not prose: the read the page tells you to run, on the tree it ships in.
    bindir = _stub_gh(tmp_path / "gh", "r1\tself-hosted-x64,ubuntu-latest")
    r = _run(
        "--status",
        env=_env(tmp_path, PATH=f"{bindir}:{os.environ['PATH']}"),
        cwd=REPO_ROOT,
    )
    assert r.returncode == 4, (
        "`--status` on THIS tree must refuse (4) rather than report coverage over the blocks it "
        f"could not read — the runbook says so; got {r.returncode}: {r.stderr}"
    )
    assert "STATIC label set" in r.stderr, r.stderr
    assert "online runner(s)" not in r.stderr, (
        "a partial read printed per-label answer rows — the no-verdict arms must run BEFORE the "
        f"loop, or a refusal is outvoted by the labels that did parse: {r.stderr}"
    )


def _line_of(path: Path, needle: str) -> int:
    for i, line in enumerate(path.read_text().splitlines(), start=1):
        if needle in line:
            return i
    raise AssertionError(f"{path} no longer contains {needle!r} — re-anchor this pin")



# ── 8. a missing installer is a FAIL, not a silent skip ─────────────────────────────────────
def test_memory_ci_runners_exit_contract_is_intent_gated():
    """`MEMORY.md` is the shortcut file an agent reads MID-CODE, so its exit contract must match.

    This PR edits the `[ci-runners]` line, and it stated the OLD contract: *"`0` exits 5, a partial
    pool prints ⚠️ PARTIAL"*. At this head a zero-answer bare pin exits `5` only when the invoking
    shell sets `CI_RUNNER_OS_LABEL=on|auto`; under the shipped default it reports both readings and
    exits `0`. A reader keying on that line took a bare `--status` returning `0` as "no zero-answer
    label" — the fail-open direction, in the one file that is read without the runbook open. The
    doc's exit list was updated for the intent read; this line was not.

    Mutation: restore the unqualified phrasing -> RED. The assertion is the QUALIFIER's presence,
    not the whole sentence, so the line can be rewritten without re-pinning prose.
    """
    text = (REPO_ROOT / "MEMORY.md").read_text()
    m = re.search(r"^\[ci-runners\]:.*$", text, re.MULTILINE)
    assert m is not None, "MEMORY.md lost its `[ci-runners]` line — re-anchor this pin"
    line = m.group(0)
    assert "exits 5" in line, (
        "the `[ci-runners]` line no longer states the exit contract at all — re-anchor this pin "
        "rather than deleting it"
    )
    assert "exits 5 ONLY when" in line and "reports BOTH readings" in line, (
        "MEMORY.md's `[ci-runners]` line states the exit-5 contract WITHOUT the intent gate — a "
        f"bare `--status` exiting 0 then reads as 'no zero-answer label': {line!r}"
    )


def test_memory_facts_this_pr_does_not_measure_are_not_offset_shifted():
    """⛔ MEMORY.md IS GRADED HERE TOO — AND A `git diff -U0` DELTA WAS APPLIED TO ITS PROSE.

    A "re-derive every ref" pass over this PR applied one constant (`+55`, a line-offset delta)
    to THREE numbers in `MEMORY.md` that this change never measured: `[docs]`'s worked example
    moved one of its three spellings (`:39205` → `:39260`, the other two left), and
    `[silent-loss]`'s measured box fact moved both loopback ports (`:6379`/`:16379` →
    `:6434`/`:16434`). Neither line has anything to do with the CI-runner label contract, and
    `MEMORY.md` is read by lanes that never diff it against `main` — so the drift is silent.

    Both pins are INVARIANTS, not fresh magic numbers, so a legitimate future edit still passes:

    * the `[docs]` spellings (`:<n>`, `L <n>`, `line <n>`) are one worked example of the SAME
      anchor, so they must carry ONE number — a shift of any one of them reds the sentence;
    * the `[silent-loss]` ports are a MEASURED box fact that `tortoise/event_store.py`
      (`_store_identity`) names for the same two stores, so the two files must agree.

    Mutation: restore either `+55` value (`:39260`, `:6434`/`:16434`) → RED. Measured: pre-fix the
    three spellings report `('39260', '39205', '39205')` and neither shifted port appears in
    `event_store.py`'s docstring.
    """
    text = (REPO_ROOT / "MEMORY.md").read_text()

    docs_line = re.search(r"^\[docs\]:.*$", text, re.MULTILINE)
    assert docs_line is not None, "MEMORY.md lost its `[docs]` line — re-anchor this pin"
    example = re.search(r"plus `:(\d+)`/`L (\d+)`/`line (\d+)`", docs_line.group(0))
    assert example is not None, (
        "MEMORY.md's `[docs]` entry no longer carries its worked example of the three spellings "
        "(`:N`, `L N`, `line N`) — re-anchor this pin rather than deleting it"
    )
    spellings = example.groups()
    assert len(set(spellings)) == 1, (
        "the `[docs]` entry's three spellings are one worked example of the SAME anchor, so they "
        f"must carry one number — a line-offset pass moved one of them: {spellings!r}"
    )

    silent = re.search(r"^\[silent-loss\]:.*$", text, re.MULTILINE)
    assert silent is not None, "MEMORY.md lost its `[silent-loss]` line — re-anchor this pin"
    pair = re.search(r"two loopback servers `:(\d+)`/`:(\d+)`", silent.group(0))
    assert pair is not None, (
        "MEMORY.md's `[silent-loss]` entry no longer states the two-loopback-servers measurement "
        "— re-anchor this pin rather than deleting it"
    )
    store_identity = (REPO_ROOT / "tortoise" / "event_store.py").read_text()
    for port in pair.groups():
        assert f"localhost:{port}" in store_identity, (
            f"`[silent-loss]` cites loopback port :{port}, but `tortoise/event_store.py` "
            "(`_store_identity`, the seam the sentence is about) names no such store — the entry's "
            "measured pair must match the source it explains, and a constant shift breaks it "
            "without touching a single word"
        )


# ── 8. a missing installer is a FAIL, not a silent skip ───────────────────────────────────────
def test_a_missing_installer_fails_collection_instead_of_skipping(tmp_path: Path):
    """Copied one directory down, the module's own `REPO_ROOT` has no installer → it must go RED.

    This is the non-vacuity proof for the file-level policy, measured on the same copy with the
    old module-level `pytest.mark.skipif` restored: it reported every test SKIPPED and exit 0 — a
    green suite with zero assertions run on a tree where the installer it pins is gone.
    """
    copy_root = tmp_path / "copy"
    (copy_root / "tests").mkdir(parents=True)
    copied = copy_root / "tests" / "test_ci_runner_x64_install.py"
    copied.write_text(Path(__file__).read_text())

    r = subprocess.run(
        # `--noconftest`: the throwaway tree gets no conftest at all (this repo's `tests/conftest.py`
        # forbids collecting under a shared temp dir, and a stray ancestor conftest is not the
        # subject here). The copied module imports nothing but the stdlib and pytest.
        # `-x`: the proof is that the MODULE goes red, so the first failure is the whole answer —
        # without it the nested run re-proves it once per arm and outlives its own timeout.
        # ⛔ `--rootdir` IS NOT COSMETIC: without it the nested pytest resolves the ini/rootdir
        # upward out of the throwaway tree and inherits this repo's configuration, whose test paths
        # it then walks — measured here as a silent 300 s hang with no output, i.e. the
        # non-vacuity proof timing out instead of proving anything.
        [
            sys.executable, "-m", "pytest", str(copied), "-x", "-q",
            "-p", "no:cacheprovider", "--noconftest", f"--rootdir={copy_root}",
        ],
        capture_output=True, text=True,
        cwd=str(copy_root),
    )
    assert r.returncode != 0, f"a missing installer must FAIL, not pass or skip: {r.stdout}{r.stderr}"
    assert "skipped" not in r.stdout, f"a missing installer must never be a skip: {r.stdout}"
    assert "installer not found" in (r.stdout + r.stderr), r.stdout + r.stderr


# ── 8f. the `CI_RUNNER_OS_LABEL` writers: one reader, ZERO writers, said plainly ────────────
def test_the_os_label_flag_describes_its_writers_without_asserting_the_live_box():
    """⛔ A WRITER THAT DOES NOT EXIST WAS ASSERTED, AND SO WAS A BOX NO CHECKOUT CAN READ.

    `CI_RUNNER_OS_LABEL` guards the version-pin carve-out: THIS RUN'S RESOLUTION keeps
    `ubuntu-24.04` — `on`, or `auto` on a 24.04 host — and `off`/unset **or a declining `auto`**
    drops it. The flag arrived with the repair (its READER), and two mistakes were made
    around it in opposite directions. First, three places asserted a WRITER that did not exist yet
    ("BOTH writers read it", "the live pool's own state", "cannot revert an APPLIED owner departure
    with no switch involved") — so an operator read a pin as protected that a plain
    `--repair-labels` reverts. Then, once the install-side writer existed (#10275), the correction
    ("ONE reader … nothing WRITES it") became the stale half: the writer is now `resolve_os_label`
    in this tree, the autoscaler mirrors it in `_os_labels`, and the schedule renders it into the
    timer.

    Both halves are pinned, because both failures read as diligence. A claim about the LIVE BOX's
    own environment FAILS (no checkout can read a unit's `Environment`), and the WRITERS this tree
    actually has must be named — so deleting the paragraph instead of restating it reds too.

    Two-way over the two artifacts a lane or an operator reads (the runbook and the installer
    header): a claim that a second writer exists FAILS, and the corrective disclosure must be
    PRESENT — so deleting the paragraph instead of restating it reds too. The whitespace is
    normalised before the match: these are wrapped prose, and `installer`-style wrapping must not
    decide whether a claim is visible.

    ⛔ AND THE SAME CLAIM WAS REACHED ONE STEP FURTHER: a statement about the LIVE UNIT's own
    environment. "what this fleet's unit has today" (installer header), "so nothing exports it
    there" and "nothing exports it yet" (runbook) assert what `runner-autoscale.service` carries,
    which no checkout can read — the reviewer's remaining item on this is explicitly UNVERIFIED
    without `systemctl show -p Environment runner-autoscale.service`, which is the check the runbook
    itself prints. The tree can only speak for the TREE, so the sentences must be tree-scoped ("this
    tree exports none", "the unit is not readable from here"); asserting the box's state is how the
    page sent an operator to a heal that reverts #6897's departure while saying it was protected.

    ⛔ AND TWICE THE PHRASE LIST WAS CLOSED ON THE SENTENCES, NOT THE CLASS (review of `4cfdb8a72`,
    P2-1). The section preamble — the artifact an operator reads FIRST, and the one that draws the
    operational conclusion — said "the flag is unset on every box here and every row below that says
    `off`/unset is the live one", which is the same unreadable claim in fresh words, 150 lines above
    the page's own "CANNOT BE READ OFF THIS PAGE" and its "Re-measure, never assume" block. A
    blacklist cannot close a class on its own, so it is closed from BOTH ends: the surviving
    phrasings are in `forbidden` below, AND the tree-scoped disclosure is in `required` — deleting
    the paragraph instead of restating it reds too. The external take (rung 3, GitHub REST docs for
    self-hosted runners) is why the fix is a MEASUREMENT pointer and not a different assertion: a
    runner's labels and its registered state are SERVER-side, read back through
    `gh api repos/<owner>/<repo>/actions/runners`, so no checkout can hold them.

    Non-vacuity (measured): with the pre-fix wording restored, "BOTH writers read it", "the live
    pool's own state", "cannot revert an APPLIED owner departure with no switch involved", "— what
    this fleet's", "so nothing exports it there", "nothing exports it yet", "unset on every box" and
    "every row below that says" each red on their own; deleting the required disclosure reds on
    "not a fact this page holds".
    """
    def flat(text: str) -> str:
        return re.sub(r"\s+", " ", text)

    runbook = flat((REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text())
    installer = flat(INSTALLER.read_text())

    forbidden = {
        "BOTH writers read it": "the tree has ONE reader (this repair) and nothing writes the flag",
        "the live pool's own state": "nothing exports the flag, so unset is the state to assume",
        "the live fleet is opted in": "the pins were attached WITHOUT the switch",
        "cannot revert an APPLIED owner departure with no switch involved": (
            "unset IS `off`, so a plain repair IS #6897's recorded revert"
        ),
        "— what this fleet's": (
            "the unit's own `Environment` is not readable from a checkout, so the page must tell the "
            "operator to MEASURE it (`systemctl show -p Environment runner-autoscale.service`) "
            "instead of asserting what it carries"
        ),
        "so nothing exports it there": (
            "the tree exports none; whether the unit does is a measurement, not a fact this page holds"
        ),
        "nothing exports it yet": (
            "the tree exports none; whether the unit does is a measurement, not a fact this page holds"
        ),
        "unset on every box": (
            "a checkout cannot read a box's unit — `systemctl show -p Environment "
            "runner-autoscale.service` is the measurement, so the page may only say what the TREE "
            "exports"
        ),
        "nothing in this tree exports it yet": (
            "the schedule writer renders the value into the timer, so `off` on a hand-run command is "
            "the ABSENCE of that writer's environment, not the absence of a writer"
        ),
        "the computed set never carries an `ubuntu-<version>`": (
            "`resolve_labels` appends `$OS_LABELS` on every arm after its `case`, so under "
            "`on|auto` the computed set DOES carry `ubuntu-24.04` and the repair ADDS it — the "
            "sentence denies the one path that re-applies the #6897 mitigation"
        ),
        "Both belong to #10275": (
            "that framing made the page defer its own subject to a PR that IS this branch; the "
            "`_preserve_labels` drop is a NAMED residual here, and the re-attach path is "
            "`--repair-labels`"
        ),
        "an empty answer is the expected one today, since nothing in this tree writes the flag": (
            "the schedule writes it and `systemctl show -p Environment` is the read, so an empty "
            "answer is the `off` row rather than the expected state"
        ),
        "every row below that says": (
            "which row is LIVE is per-box state, so the page may only say which row an unexported "
            "repair takes — the fleet is read back through `gh api …/actions/runners` (I took this "
            "from the REST docs for self-hosted runners: registered labels are server-side state)"
        ),
    }
    for artifact, text in (("docs/ops/ci-runner-x64.md", runbook), ("tools/install-ci-runner-x64.sh", installer)):
        for claim, why in forbidden.items():
            assert claim not in text, (
                f"{artifact} claims {claim!r} about `CI_RUNNER_OS_LABEL`, but {why} — a repair run "
                "with the flag unset DROPS the version pin, so that sentence would send an operator "
                "to a heal that reverts an applied owner departure believing it was protected"
            )

    required = {
        "tools/install-ci-runner-x64.sh": (
            installer,
            (
                "THE FLAG HAS TWO SIDES IN THIS TREE",
                "resolve_os_label",
                "Export `CI_RUNNER_OS_LABEL=on` to KEEP one",
            ),
        ),
        "docs/ops/ci-runner-x64.md": (
            runbook,
            (
                "Both sides now live in this tree",
                "resolve_os_label",
                "not a fact this page holds",
                # the writer the page must name, and the read that replaces guessing
                "the only WRITER is the SCHEDULE",
                "systemctl show -p Environment runner-autoscale.service",
                # the UNION half: `on|auto` ADDS the pin, it is not only a preservation
                "ADDS it to a runner that lacks it",
                # the residual is named, not deferred to a PR
                "NAMED residual",
            ),
        ),
    }
    # ⛔ THE RUNBOOK'S "ADDS it" IS BACKED BY THE INSTALLER'S OWN APPEND POINT, not by prose: the
    # OS label rides on EVERY `resolve_labels` arm, after its `case`, which is what makes the union
    # carry it under `on|auto`. Without this pair the runbook could keep the sentence while the code
    # stopped honouring it.
    assert 'LABELS="$LABELS$OS_LABELS"' in installer, (
        "`resolve_labels` no longer has its single unconditional append point "
        "(`LABELS=\"$LABELS$OS_LABELS\"`) — then the runbook's \"the repair ADDS it\" is false and "
        "the #6897 mitigation has no re-apply path outside a fresh install"
    )
    for arm in ("LABELS=\"$ARCH_LABEL,$FALLBACK_LABEL\"", "LABELS=\"$ARCH_LABEL\""):
        assert arm in installer, f"`resolve_labels` lost the arm {arm!r} the append point completes"

    for artifact, (text, fragments) in required.items():
        for fragment in fragments:
            assert fragment in text, (
                f"{artifact} no longer states {fragment!r} — the flag has one reader and zero "
                "writers in this tree (the install-side emitter is open PR #10275), and that is the "
                "fact an operator needs before running the repair"
            )


# ── 8g. the carve-out lead-in promises the writer roles instead of trailing off ───────────────
def test_the_carveout_lead_in_names_the_writer_roles_instead_of_trailing_off():
    """⛔ THE LEAD-IN ENDED AT A DANGLING COLON, AT THE EXACT POINT IT PROMISED TWO WRITERS AGREE.

    Review of `4cfdb8a72` (P3-2). `docs/ops/ci-runner-x64.md`'s carve-out bullet read:

        … and both are what `_preserve_labels` drops on re-registration, except that it reads NO
        flag yet: **ONE writer here:**

    The clause stops at a colon with nothing after it, and the numbered list that follows is NOT
    its continuation (it starts with `1. **`ubuntu-<version>`**`), so a reader of the carve-out
    contract is left with a dangling referent exactly where the two writers are being promised to
    agree. The installer header carries the complete sentence
    (`tools/install-ci-runner-x64.sh:58`), so this is leftover text from the `c725ab7f5` rewrite,
    not a deliberate omission.

    WHAT IS PINNED, and why it is not another phrase blacklist. Three properties of the LEAD-IN
    PARAGRAPH itself (from the "TWO NAMED CARVE-OUTS" bullet to the first numbered item):
      1. it is not TRUNCATED — a lead-in whose last character is `:` promises a continuation the
         numbered list does not carry;
      2. it still states the ROLE (`reads`/`reading` NO flag) — the fact an operator needs, and
         the one a "fix" that simply deletes the dangling clause would silently drop;
      3. it NAMES the writer that can put the class back (`resolve_os_label` / `_preserve_labels`)
         — the dangling clause promised a writer and named none, which is how it survived a pin
         that only checked the flag's reader count.

    Non-vacuity (measured at 9dc9d727f, each mutation restored afterwards): with the pre-fix lead-in
    restored the truncation check reds on its own; deleting `#10275` reds on its own; deleting the
    `reading NO flag` clause reds on its own.
    """
    doc = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text().splitlines()

    starts = [i for i, line in enumerate(doc) if line.startswith("- **⚠️ TWO NAMED CARVE-OUTS")]
    assert len(starts) == 1, f"expected exactly one carve-out bullet, found {len(starts)} — re-anchor this pin"
    start = starts[0]
    numbered = [i for i in range(start, len(doc)) if re.match(r"^\s+1\. ", doc[i])]
    assert numbered, "the carve-out bullet no longer carries a numbered list — re-anchor this pin"
    lead_in = re.sub(r"\s+", " ", " ".join(doc[start:numbered[0]])).strip()

    assert not lead_in.endswith(":"), (
        "the carve-out lead-in ends at a colon with nothing after it — the numbered list below is "
        f"not its continuation, so the clause is truncated: {lead_in[-120:]!r}"
    )
    assert re.search(r"read(?:s|ing)? NO flag", lead_in), (
        "the carve-out lead-in no longer states that `_preserve_labels` reads NO flag — that role "
        f"statement is the operator-visible fact the clause carried: {lead_in[-160:]!r}"
    )
    assert re.search(r"resolve_os_label|_preserve_labels", lead_in), (
        "the carve-out lead-in no longer NAMES the writer that can put the class back — a clause "
        "that promises a writer and names none is what dangled in the first place: "
        f"{lead_in[-160:]!r}"
    )


# ── 9. a sibling test's runbook CITE is a reader instruction too ───────────────────────────────
def test_the_autoscale_tests_runbook_refs_land_on_what_they_name():
    """A sibling test's runbook cite is a reader instruction like any other, and nothing read it.

    `tests/test_runner_autoscale.py` argues why `ubuntu-24.04-arm` stays dropped and cites a line
    span for the sentence it leans on ("the ARM64 VMs register their own markers"). The number was
    right on `main`; this PR's own measurement paragraph was inserted ABOVE it, so `:33-34` came to
    name the `ubuntu-latest = 0 of 12` paragraph instead. No test read the cite at all — the same
    only-range-checked class `test_the_runbooks_cross_file_refs_land_on_what_they_name` exists for,
    one direction over (a test citing the runbook, not the runbook citing a workflow).

    Mutation: restore `:33-34` in that docstring -> RED (the span says `ubuntu-latest = 0 of 12`,
    not the ARM64 sentence).
    """
    sibling = (REPO_ROOT / "tests" / "test_runner_autoscale.py").read_text()
    # the span may be written `(`:NN-MM`)` or `(`:NN-MM`, `docs/ops/…`)` — both name the same lines,
    # so the citation is matched on the SPAN and not on how the sentence closes its parenthesis.
    m = re.search(r"the ARM64 VMs register their own markers \(`:([0-9]+)-([0-9]+)`", sibling)
    assert m is not None, (
        "`tests/test_runner_autoscale.py` no longer cites a runbook span for the ARM64-marker "
        "sentence — re-anchor this pin rather than deleting it"
    )
    lo, hi = int(m.group(1)), int(m.group(2))
    lines = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text().splitlines()
    assert 1 <= lo <= hi <= len(lines), f"cite :{lo}-{hi} is outside the runbook's {len(lines)} lines"
    span = "\n".join(lines[lo - 1 : hi])
    assert "ARM64 VMs register" in span, (
        f"`tests/test_runner_autoscale.py` cites docs/ops/ci-runner-x64.md:{lo}-{hi} for the "
        f"arm64-marker sentence, but that span is {span!r} — re-derive the ref, do not offset it"
    )


# ── 12. the narrowed keep is described as narrowed, everywhere it is described ────────────────
def test_no_surface_claims_the_repair_keeps_the_whole_version_pinned_class():
    """⛔ A KEEP THAT IS NARROWED IN CODE AND WIDE IN PROSE IS THE FALSE-ARCHITECTURE CLAIM BACK.

    `--repair-labels` keeps ONLY `$OS_LABEL` (`if [ "$l" = "$OS_LABEL" ]`, and every other member of
    the family is printed `NOT KEPT:`) — deliberately, because keeping `ubuntu-24.04-arm` is how an
    x86_64 runner serves an ARM64 job and produces a wrong artifact. The instruction read by the
    next maintainer is the COMMENT and the RUNBOOK, not the `case` arm, so a sentence saying the
    repair "keeps the class" licenses exactly the state the narrowing exists to forbid.

    This is not hypothetical: the claim was removed from two workflow comments, then from
    `runner_autoscale.py::_preserve_labels`, and each time it survived in a SIBLING sentence that
    no test read (the re-registration branch of `tools/runner_autoscale.py` here, and the runbook
    sentence that contradicted its own "TWO NAMED CARVE-OUTS" section ON THE SAME PAGE). So the pin
    is
    mechanical and covers every surface that describes the repair, not the one line a review named.

    Mutation: restore any of the three `keeps the class` sentences -> RED on the file it is in.
    """
    surfaces = [
        REPO_ROOT / "tools" / "runner_autoscale.py",
        REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md",
        REPO_ROOT / "MEMORY.md",
        REPO_ROOT / "tests" / "test_runner_autoscale.py",
        REPO_ROOT / "tests" / "test_reporting_workflow_concurrency.py",
    ]
    wide = re.compile(r"keep[s]?\s+the\s+(whole\s+)?class", re.IGNORECASE)
    offenders: list[str] = []
    for path in surfaces:
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if wide.search(line):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{n}: {line.strip()}")
        # a claim can also be WRAPPED across two prose lines, which the per-line scan above cannot
        # see — normalise before concluding the surface is clean (#10275: the surviving sentence in
        # the runbook was a wrap of the one the review had already removed elsewhere).
        joined = re.sub(r"\s+", " ", path.read_text())
        if wide.search(joined) and not wide.search(path.read_text()):
            offenders.append(f"{path.relative_to(REPO_ROOT)}: (wrapped) {wide.search(joined).group(0)!r}")
    assert not offenders, (
        "the repair keeps `$OS_LABEL` and DROPS the rest of the version-pinned family "
        "(`NOT KEPT:`), so no surface may say it keeps the class — a narrowed keep described as "
        "wide is the false-architecture claim the narrowing removed: " + "; ".join(offenders)
    )

    # ...and the narrowed truth is actually STATED where a maintainer looks, not merely un-denied.
    # (whitespace-normalised: both files wrap this sentence across two lines.)
    narrowed = re.compile(r"dropping the rest of the family|drops? the rest of the family", re.IGNORECASE)
    autoscale = re.sub(r"\s+", " ", (REPO_ROOT / "tools" / "runner_autoscale.py").read_text())
    assert narrowed.search(autoscale), (
        "`_preserve_labels`'s residual must name the narrowing (`$OS_LABEL` kept, the rest dropped) "
        "— an unstated narrowing reads as the wide keep this pin forbids"
    )
    runbook = re.sub(r"\s+", " ", (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text())
    assert narrowed.search(runbook), (
        "the runbook must name the narrowing too — it is the page an operator reads before running "
        "`--repair-labels`"
    )


# ── 8j. the relays a SIBLING test file makes into the runbook and the tree ──────────────────
_CITING_TEST_FILE = "tests/test_ci_selection.py"


def test_the_relays_a_sibling_test_file_makes_land_on_what_they_name():
    """⛔ EVERY PIN ABOVE READS THIS FILE; A SIBLING'S RELAYS WERE UNSCANNED, AND ONE DRIFTED.

    `tests/test_ci_selection.py` tells a maintainer that `docs/ops/ci-runner-x64.md` and the
    capstone pin's re-cut history both advertise
    `test_the_changes_job_carries_no_job_scope_env` — the reference-surface relay for #10186
    FINDING 1. While re-deriving this PR's own refs, that runbook citation was moved to `:474` by
    a constant: at this head `:474` is a BLANK LINE inside a fenced block (473 closes the fence,
    475 opens "If a runner is gone …") and the sentence naming the test is the file's only
    occurrence of it, at `:862`. Nothing redded, because every pin above scans THIS file's
    citations and `tests/test_ci_selection.py` is in none of their surfaces — so the one file
    whose relay drifted was the one file no pin read.

    A blank-line target is worse than a stale one, because the reader concludes the assertion is
    gone. All three citations in the sibling file are pinned here, two-way: a citation this pin
    does not know FAILS (add it rather than leaving it unchecked), a known site that stopped
    citing FAILS (the pin must not silently shrink), and each citation must land on the line that
    says the thing its own paragraph claims.

    Non-vacuity (measured): with the pre-fix citation (runbook `:474`, named that way in this
    docstring rather than as a `path:line` ref, so 8e's scan does not read it as a claim) the
    landing check reds on ``cites …:474, but that line is ''``; re-pointed at `:862` it
    is GREEN; re-pointed at `:448` (where the sentence lives on `origin/main`, i.e. a plausible
    offset re-derivation) it reds again — which is what makes this a landing check and not a
    range check.

    ⛔ AND THE SURFACE IS DISCOVERED, NOT NAMED, BECAUSE NAMING IT IS WHAT LET THE DRIFT THROUGH.
    The pin as first written hard-coded ONE sibling file, so it reproduced the defect it exists to
    remove at the next level up: `tests/test_reporting_workflow_concurrency.py` relays the same
    runbook by number (`:25-26`, the two inventory rows it contrasts) and sat outside every pin for
    the same reason `tests/test_ci_selection.py` did — a scan surface that names its files is
    incomplete the moment a file is added, and the file it misses is unread in BOTH directions. So
    every OTHER `tests/**/*.py` is now scanned for runbook citations and folded into the same
    two-way anchor set: a runbook citation in a sibling this pin does not know FAILS, and an anchor
    nothing cites FAILS. Only the runbook is discovered — a sibling's citations into the *tree* are
    that file's own business, and requiring anchors for them would widen this pin into an unrelated
    ref audit. A `:N-M` range is anchored on its first line.

    Non-vacuity for the discovered half (measured): re-pointing `tests/test_reporting_workflow_
    concurrency.py`'s citation at a line that does not carry the inventory row reds with `cites
    docs/ops/ci-runner-x64.md:<n>, but that line is …`; with this pin absent the same edit is
    silent, because no other surface reads that file.

    ⛔ AND A CITE INTO A FILE THIS BRANCH EDITS IS ANCHORED BY SENTENCE, NOT BY LINE NUMBER. The
    capstone relay below was re-derived seven times and falsified an eighth by the commit that
    inserted 56 lines above it — a number is asserted by nothing between edits, so it decays
    silently, which is the exact defect this pin exists to refuse one level up. `symbol_citations`
    holds those anchors: the target must carry the sentence exactly once, so the relay is verified
    while the address can never go stale. ⛔ What is NOT asserted is that the citing paragraph still
    points at the target — the block below records why that check was written, measured DEAD and
    removed rather than shipped; read it before adding that clause back.

    ⛔ A CITE INTO A GROWING IMPORT BLOCK IS THE SAME SHAPE EVEN IN A FILE THIS BRANCH DOES NOT
    EDIT, and that is not hypothetical: the /docs guard's import citation moved under this pin
    because ANOTHER merge (#11623) appended one import line to the top of that file, so the cited
    line started pointing at a sibling import and this pin redded on `main` with nothing in the
    citing file touched. The one anchor this pin puts INSIDE that file is a symbol now — the
    address of an import is a function of every branch that ever added one above it.
    """
    # (target file, cited line) -> a regex the CITED LINE ITSELF must match
    anchors: dict[tuple[str, int], str] = {
        # ⛔ the /docs guard's import used to be anchored here, at
        # ("tests/test_website_docs_consistency.py", 56). It is a SYMBOL citation now: the measured
        # reason is in this test's docstring and in `symbol_citations` below, where the sentinel
        # that replaced the number lives.
        # the reference-surface relay that drifted: the runbook sentence naming the test
        # ⛔ 879, not 869: this PR inserts ten lines in the accepted-cost list above this
        # sentence (the fifth reason, `test-record-postgres`'s client-major pin), so the
        # relay was re-derived from THIS head rather than carried forward — the same
        # discipline this comment already records for the 866 → 869 move.
        ("docs/ops/ci-runner-x64.md", 1040): r"test_the_changes_job_carries_no_job_scope_env",
        # ⛔ the capstone pin's re-cut history is NOT here, and its absence is the fix, not a gap:
        # it used to be ("tests/test_capstone_preregistration_9075.py", 1703), and that number was
        # re-derived SEVEN times (1590 → 1596 → 1673 → 1682 → 1693 → 1701 → 1703) because the
        # target is a file this branch edits. The eighth falsification needed no edit at all: the
        # commit that added the paragraph arguing against re-deriving numbers inserted 56 lines
        # above the sentence and left the cite pointing at an unrelated `#:` line, redding this
        # pin. Re-deriving to 1759 would only re-arm that decay. It is a SYMBOL citation now —
        # see `symbol_citations` below, which anchors on the SENTENCE the target must carry.
        # The ninth re-derivation is why the number is gone rather than bumped one more time:
        # `origin/main` carried it to 1687 (#10525's E3 class-set arms) while this branch was
        # removing it, so the merge of those two heads is exactly the shape a number cannot
        # survive. The symbol citation is the only form that is true on BOTH sides.
        # the four fleet observers' prose (`:25-26`): the inventory row it contrasts — the
        # moving alias the observers must NOT pin to, which the version pin below it replaces
        ("docs/ops/ci-runner-x64.md", 25): r"^\| `ubuntu-latest` \|",
        # the POOL-ONLY class rule: the vocabulary `tests/test_runner_tool_contract.py`'s new
        # `_POOL_ONLY_LABEL` arm is written against (#10511 review)
        ("docs/ops/ci-runner-x64.md", 62): r"not a spelling but a CLASS",
    }

    # (citing file, target file, sentinel regex) — citations written WITHOUT a line number.
    # ⛔ THE LINE NUMBER IS THE PART THAT DECAYS, so for a relay into a file this branch EDITS the
    # number is not the assertion: the SENTENCE is. Each sentinel must match EXACTLY ONE line of
    # the target, so a deleted sentence (no relay left) and a duplicated one (no single landing
    # site) both red. The `path:line` half above keeps discovering every NUMERIC citation —
    # including any new one somebody adds to these files — so dropping this one number does not
    # open a hole in the two-way scan.
    #
    # ⛔ DELIBERATELY NOT CHECKED: whether the CITING paragraph still points at the target. A
    # version of that check was written and measured DEAD — the citing file names the target twice
    # and the symbol five times, so "the target appears near the symbol" stays true after the
    # parenthetical is deleted. A check that cannot fail reads as coverage it does not provide,
    # which is the defect this whole pin exists to refuse, so it was removed rather than shipped.
    # Its absence loses no verdict: if that parenthetical is dropped, no relay is wrong — the
    # sentence still exists, still names the test, and the other two anchors still land.
    symbol_citations: list[tuple[str, str, str]] = [
        (
            # the capstone pin's re-cut history, which advertises this test's name (#10186). Cited
            # by symbol because the line was re-derived seven times and falsified an eighth by a
            # commit that inserted 56 lines above it (see `anchors`).
            _CITING_TEST_FILE,
            "tests/test_capstone_preregistration_9075.py",
            r"and job scope is now forbidden by `test_the_changes_job_carries_no_job_scope_env`",
        ),
        (
            # the runbook's `pool-split` residual table: the canary row the producer exemption
            # cites (#10897). Cited by SYMBOL for the reason this pin's own rule gives — the
            # target is a file THIS BRANCH EDITS (the four `python-ci.yml:NNNN` re-cites and the
            # #10237 canary paragraph), so a number would need re-deriving on every edit and
            # would decay silently between them. The sentinel is the row's own claim, so a
            # reworded or removed row reds rather than pointing at a blank line.
            _CITING_TEST_FILE,
            "docs/ops/ci-runner-x64.md",
            r"`test \(i\)` \(\*\*the canary\*\*\) was taken by `pi-runner-vm-5` \(ARM64\) and killed at 32 m 12 s",
        ),
        (
            # the /docs guard's import of the schema types the citing paragraph names (#9607).
            # Cited by SYMBOL for the reason the capstone row above gives, measured a second time
            # and harder: no edit by THIS branch was needed for the number to go stale — another
            # merge (#11623) inserted ONE import line at the top of that file and the cited line
            # started pointing at a sibling import. The sentinel is the import statement itself,
            # so the relay reds if the guard stops importing the types its paragraph names.
            _CITING_TEST_FILE,
            "tests/test_website_docs_consistency.py",
            r"from tortoise\.commit_schema import Point, point_content_id",
        ),
    ]

    ref = re.compile(r"((?:tests/[A-Za-z0-9_/]+\.py)|(?:docs/ops/ci-runner-x64\.md)):(\d+)")
    runbook_ref = re.compile(r"(docs/ops/ci-runner-x64\.md):(\d+)")
    # cited[target, line] -> every place that cites it, as ``file:line``, so a failure names the
    # file the reader should open — the discovered half does not live in _CITING_TEST_FILE.
    cited: dict[tuple[str, int], list[str]] = {}

    def _collect(path: Path, pattern: re.Pattern[str]) -> None:
        rel = path.relative_to(REPO_ROOT).as_posix()
        for n, line in enumerate(path.read_text().splitlines(), 1):
            for m in pattern.finditer(line):
                cited.setdefault((m.group(1), int(m.group(2))), []).append(f"{rel}:{n}")

    _collect(REPO_ROOT / _CITING_TEST_FILE, ref)
    this_file = (REPO_ROOT / "tests" / "test_ci_runner_x64_install.py").resolve()
    for sibling in sorted((REPO_ROOT / "tests").rglob("*.py")):
        if sibling.resolve() != this_file:
            _collect(sibling, runbook_ref)
    assert cited, (
        "no surface cites the runbook or the tree any more — re-anchor this pin rather than "
        "deleting it; a pin over an empty reference set checks nothing"
    )

    unknown = sorted(set(cited) - anchors.keys())
    assert not unknown, (
        "a citation this pin does not know — re-derive it against the tree at this head and add it "
        f"to `anchors`: {unknown}"
    )
    stale = sorted(anchors.keys() - set(cited))
    assert not stale, (
        "this pin still lists citations nothing makes — a pin over refs that were re-worded or "
        f"removed is pinning nothing: {stale}"
    )

    wrong: list[str] = []
    for (target, n), places in sorted(cited.items()):
        path = REPO_ROOT / target
        assert path.is_file(), f"{places} cites a missing file: {target}"
        lines = path.read_text().splitlines()
        assert 1 <= n <= len(lines), f"{target}:{n} is past EOF ({len(lines)} lines)"
        if not re.search(anchors[(target, n)], lines[n - 1]):
            wrong.append(
                f"{places} cites {target}:{n}, but that line is "
                f"{lines[n - 1].strip()!r}"
            )
    assert not wrong, (
        "a citation names a line that does not say it — re-derive the number at this head: "
        + "; ".join(wrong)
    )

    # ── the symbol citations: no number, so nothing to re-derive ────────────────────────────
    for citer, target, sentinel in symbol_citations:
        target_path = REPO_ROOT / target
        assert target_path.is_file(), f"symbol citation names a missing file: {target}"
        hits = [
            n for n, line in enumerate(target_path.read_text().splitlines(), 1)
            if re.search(sentinel, line)
        ]
        assert len(hits) == 1, (
            f"{citer} cites {target} by SYMBOL, so the sentence it anchors on must exist exactly "
            f"once in that file — found {len(hits)} match(es) at {hits}. A deleted sentence is a "
            "relay that no longer says what the citing paragraph claims; a duplicated one no "
            "longer identifies a single landing site. Re-anchor on the sentence the tree carries."
        )


# ── 8i. the wedged section's REPAIR COMMANDS — an operator RUNS these, so they must run ───────
def test_the_wedged_sections_restore_command_can_run_and_reaches_every_detached_instance():
    """⛔ THE REPAIR IS AN EXECUTABLE INSTRUCTION, AND THE OBVIOUS FORM IS A SILENT NO-OP.

    At the reviewed head the restore line read

        uv run python tools/install-ci-runner-x64.sh --repair-labels   # restores it once ...

    which has two independent defects. (1) `tools/install-ci-runner-x64.sh` is
    `#!/usr/bin/env bash` (case/esac, `[[ ]]`), so `uv run python <that file>` is a SyntaxError and
    every other in-tree invocation of it is direct. (2) `--repair-labels` never enumerates the
    pool: it loops `seq 1 "$COUNT"` and the installer's `DEFAULT_COUNT` is 2, so with no `--count`
    only instances 1-2 are visited. The registrations the same section tells the operator to
    detach are `/opt/gh-runner-x64-{4,6,7,8}` — NONE of them — and each unconfigured instance
    prints `skip: … is not configured` while the loop exits 0: a success exit over a repair that
    touched nothing, in the one document a human reaches for when CI serves nothing.

    Non-vacuity: with the pre-fix line this reds on BOTH arms — the interpreter arm (it is the only
    `uv run python <x>.sh` form in the tree) and the `--count` arm (it carried neither a direct
    invocation nor a count).
    """
    doc = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text().splitlines()
    start = next(
        i
        for i, line in enumerate(doc)
        if line.startswith("## A runner can be ONLINE, IDLE and serve NOTHING")
    )
    end = next((i for i in range(start + 1, len(doc)) if doc[i].startswith("## ")), len(doc))
    section = "\n".join(doc[start:end])

    # (1) NO `.sh` IS EVER HANDED TO A PYTHON INTERPRETER — not in this section, and not anywhere
    #     else in the runbook either (this was the only such form in the tree, which is how it
    #     survived review).
    wrong_interp = [
        f":{n + 1}: {line.strip()}"
        for n, line in enumerate(doc)
        if re.search(r"\bpython3?\s+\S*\.sh\b", line)
    ]
    assert not wrong_interp, (
        "the runbook runs a BASH script through the Python interpreter — `uv run python <x>.sh` is "
        "a SyntaxError and the installer is `#!/usr/bin/env bash`. Invoke it directly: "
        + "; ".join(wrong_interp)
    )

    # (2) THE RESTORE INVOCATION MUST PASS A `--count` THAT REACHES EVERY INSTANCE THE SECTION
    #     DETACHES. `--repair-labels` loops 1..COUNT, so the default (2) skips the very
    #     registrations this section names — and still exits 0.
    restore = [
        (n + 1, line.strip())
        for n, line in enumerate(doc)
        if "install-ci-runner-x64.sh" in line
        and "--repair-labels" in line
        and not line.lstrip().startswith("#")
        and start < n < end
    ]
    assert restore, (
        "the wedged section no longer tells an operator how to restore the detached fallback "
        "label — re-anchor this pin rather than deleting it"
    )
    named = [
        int(n)
        for group in re.findall(r"/opt/gh-runner-x64-\{([\d,\s]+)\}", section)
        for n in group.replace(" ", "").split(",")
        if n.isdigit()
    ] + [int(n) for n in re.findall(r"/opt/gh-runner-x64-(\d+)\b", section)]
    assert named, "the section no longer names the instances it detaches — re-anchor this pin"
    highest = max(named)
    for lineno, line in restore:
        m = re.search(r"--count[= ]+(\d+)", line)
        assert m, (
            f"docs/ops/ci-runner-x64.md:{lineno} restores the label with `--repair-labels` and NO "
            f"`--count`. The installer loops 1..COUNT and `DEFAULT_COUNT` is 2, so instances "
            f"{sorted(set(named))} are never visited; each prints `skip: … is not configured` and "
            "the loop exits 0 — a success code over a repair that touched nothing."
        )
        assert int(m.group(1)) >= highest, (
            f"docs/ops/ci-runner-x64.md:{lineno} passes --count {m.group(1)}, which cannot reach "
            f"instance {highest} that this same section tells the operator to detach"
        )

    # (3) AND THE PRECONDITION TRAVELS WITH IT: the label returns only while the gate still asks
    #     for it, so `--fallback auto` (not an unconditional "restores it") is the honest promise.
    assert "--fallback auto" in section, (
        "the restore guidance no longer names the `--fallback auto` precondition — the repair only "
        "UNIONS the COMPUTED set, so `ubuntu-latest` returns only while the ARM64 pool still asks "
        "for it"
    )


# ── 8j. a TEST citing `tools/` BY LINE — the direction nothing covered ─────────────────────────
def test_the_version_pin_drop_citation_lands_on_the_drop_sentence():
    """⛔ THE THIRD DIRECTION: `tests/` → `tools/` BY LINE HAD NO PIN, SO A +182-LINE PR BROKE IT.

    `tests/test_reporting_workflow_concurrency.py` explains why the four observers are
    pool-eligible while the #6897 mitigation is engaged, and cites `tools/runner_autoscale.py` by
    LINE for the fact that `_preserve_labels` DROPS the version pin on every re-registration. This
    PR added 182 lines above that sentence (126 at the wedged block, 22 in `converge`, 13 in the
    verdict tail) and the citation kept pointing at what had moved INTO its place: the
    `fill-refused-by-provisioner` note prose, whose subject is the OPPOSITE half of the label
    contract (`--repair-labels` KEEPS). The installer→runbook and runbook→installer directions are
    pinned two-way; this one was checked by nothing, which is why it drifted silently.

    Non-vacuity: with the pre-fix number this reds, and the message names where the sentence
    actually is.
    """
    citing = (REPO_ROOT / "tests" / "test_reporting_workflow_concurrency.py").read_text()
    tool = (REPO_ROOT / "tools" / "runner_autoscale.py").read_text().splitlines()
    m = re.search(
        r"on every re-registration \(`tools/runner_autoscale\.py:(\d+)-(\d+)`",
        citing,
    )
    assert m, (
        "the `_preserve_labels` DROPS sentence lost its line citation — re-anchor this pin rather "
        "than deleting it"
    )
    start, end = int(m.group(1)), int(m.group(2))
    assert 1 <= start <= end <= len(tool), f"cites :{start}-{end}, past EOF ({len(tool)} lines)"
    text = "\n".join(tool[start - 1:end])
    actual = [
        n
        for n, line in enumerate(tool, 1)
        if "THAT DROP STANDS" in line or "DROPS the rest of the family" in line
    ]
    assert "THAT DROP STANDS" in text and "--repair-labels" in text, (
        f"the citation points at {text.strip()[:200]!r}, which is not the `_preserve_labels` drop "
        f"sentence — re-derive the number at this head (the sentence is at {actual})"
    )


def test_the_version_pinned_hosted_label_citations_land_on_the_class_boundary():
    r"""⛔ THIS PR'S OWN EXIT HUNK BROKE FOUR CITATIONS, AND ONLY THE RANGE CHECK CAUGHT IT.

    `tools/install-ci-runner-x64.sh` (2 sites) and this file (2 sites) cite
    `tools/runner_autoscale.py:<a>-<b>` for the boundary "a custom label that merely starts
    `ubuntu-<digits>` … is NOT in the class". The wedged/uncertified EXIT documentation added ~48
    lines ABOVE that block, so the cited span landed on the interpreter guard
    (`requires Python >= 3.12`) — a range check (`1 <= a <= b <= EOF`) still passed, which is
    exactly why the three sibling citations are pinned by SENTENCE. R5 of this PR's scope contract
    is "every pinned cross-file line citation still lands on the sentence it names"; this is that
    arm for the label-boundary paragraph.

    Non-vacuity: with the pre-fix numbers this reds (the span reads "requires Python >= 3.12"),
    and the message names where the sentence actually is.
    """
    tool = (REPO_ROOT / "tools" / "runner_autoscale.py").read_text().splitlines()
    sites = [
        REPO_ROOT / "tools" / "install-ci-runner-x64.sh",
        REPO_ROOT / "tests" / "test_ci_runner_x64_install.py",
    ]
    cited = set()
    for site in sites:
        for m in re.finditer(r"runner_autoscale\.py:(\d+)-(\d+)(?=`|\s|$)", site.read_text()):
            cited.add((int(m.group(1)), int(m.group(2))))
    # the two label-boundary pairs the repo cites (the `_preserve_labels` pin is separate)
    boundary = {(a, b) for (a, b) in cited if b - a == 3}
    assert boundary, f"the label-boundary citation lost its span form: {sorted(cited)}"
    actual = [
        n
        for n, line in enumerate(tool, 1)
        if "custom label that merely" in line
        or "is NOT in the class and must still be" in line
    ]
    for lo, hi in boundary:
        assert 1 <= lo <= hi <= len(tool), f"cites :{lo}-{hi}, past EOF ({len(tool)} lines)"
        span = "\n".join(tool[lo - 1 : hi])
        # ⛔ THE SENTENCE IS LINE-WRAPPED in the source (`A custom label that merely` / `starts
        # \`ubuntu-<digits>\``), so match the two fragments rather than a co-joined string — the
        # first cut of this pin asserted the co-joined form and failed on its OWN text, not on a
        # drifted citation.
        assert "custom label that merely" in span and "NOT in the class" in span, (
            f"the label-boundary citation :{lo}-{hi} does not land on the sentence it names "
            f"({span.strip()[:160]!r}) — re-derive the number at this head (the sentence is at "
            f"{actual})"
        )


def test_the_correlated_probe_figure_is_the_same_naive_count_at_this_head():
    """The runbook's `N / M` pre-strip figure is a LIVE measurement, not a dated record.

    Review round 3 (P1): `docs/ops/ci-runner-x64.md` states, in the present tense about THIS
    tree, *"it counted 90 / 13 before it stripped whole-line comments"* — the count the
    `--status` block would print if it did not refuse on this tree. The first axis had already
    been re-derived (`85` -> `87`) when #12422 added the two canary `ubuntu-latest` jobs, and the
    SECOND axis was left at `12` on the reasoning that #12422 had not touched it — true, and
    beside the point: `8126970432c9` (#12080, 2026-11-12) had moved `ubuntu-24.04` from 12 to 13
    two days before the page was re-dated to 2026-11-14, so the sentence was carrying one axis
    from a 76-job tree and the other from a 9-job tree.

    Measured across that fix: `142241697321^` -> 85 / 12, `142241697321` -> 87 / 13, `30c9e7c4d3` ->
    87 / 13, `#12464`'s head -> 89 / 13 (its `consent-key-drift.yml` contributes the job's
    `runs-on:` line and a comment line that quotes it — both are in the pre-strip population), and
    `#13098`'s head -> 90 / 13 (`cypher-diff.yml`'s single `runs-on: ubuntu-latest` line — one
    axis only, which is why the second stayed at 13 and the pin still had to be re-derived), and
    `#13596`'s head -> 88 / 13 (both housekeeping jobs LEFT `ubuntu-latest` for
    `[self-hosted, self-hosted-x64]`: one `runs-on:` line each and no comment line quoting the
    label, so the first axis fell by two and the second did not move — the mirror image of
    `#13098`). The
    rule is the sentence's own — every LINE containing `runs-on` AND the label
    token, whole-line comments included (that is what "before it stripped whole-line comments"
    means), which is a different population from the sibling job-count pin above (that one
    `yaml.safe_load`s jobs). Token boundaries keep `ubuntu-24.04` from matching a longer label;
    both rules were measured at this head and they agree, so the pin does not depend on which
    spelling a later edit chose.
    """
    runbook = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text()
    # ⛔ The sentence is LINE-WRAPPED (`… before it stripped whole-line` / `comments.`), so match
    # against a whitespace-normalised copy — the first cut of this pin matched the raw text and
    # reported "the runbook no longer states its probe figure" on its OWN line break, which is the
    # same false-negative shape the sibling label-boundary pin records.
    stated = re.search(
        r"it counted (\d+) / (\d+) before it stripped whole-line comments",
        " ".join(runbook.split()))
    assert stated is not None, (
        "the runbook no longer states its pre-strip `N / M` probe figure — re-anchor this pin "
        "rather than deleting it, or the axis it measures rots again (it has rotted twice)"
    )

    wf_dir = REPO_ROOT / ".github" / "workflows"
    naive: dict[str, int] = {}
    for label in ("ubuntu-latest", "ubuntu-24.04"):
        token = re.compile(r"(?<![\w.-])" + re.escape(label) + r"(?![\w.-])")
        naive[label] = sum(
            1
            for path in sorted([*wf_dir.glob("*.yml"), *wf_dir.glob("*.yaml")])
            for line in path.read_text(encoding="utf-8").splitlines()
            if "runs-on" in line and token.search(line)
        )

    assert (int(stated.group(1)), int(stated.group(2))) == (
        naive["ubuntu-latest"],
        naive["ubuntu-24.04"],
    ), (
        f"the runbook says the pre-strip count is {stated.group(1)} / {stated.group(2)}, the "
        f"naive count over `.github/workflows/` at this head is "
        f"{naive['ubuntu-latest']} / {naive['ubuntu-24.04']} — re-derive the sentence; do not "
        "carry an axis from the tree the page used to describe (the `ubuntu-24.04` axis sat two "
        "merges behind when this pin was written)"
    )


# ── 13. every static POOL-ONLY pin is named in the runbook's departure record ─────────────────
def test_every_pool_only_pin_is_named_in_the_runbooks_departure_record():
    r"""⛔ A PIN WITH NO `OVERRIDES:` LINE READS AS AN ACCIDENT OF HISTORY, NOT A DECISION (#13596).

    `#13596` moved `closes-coherence.yml`'s `closes-coherence` and `redis-guard.yml`'s
    `redis-guard` onto `[self-hosted, self-hosted-x64]` — a POOL-ONLY pin, the class the runbook
    refuses as a DEFAULT — and re-derived none of the page's invariant text. Review found the tree
    and the runbook DISAGREEING in three places: `exactly one job in the default tree names one`
    (three did), `Two departures are recorded below` (four existed), and `The override is scoped to
    ONE job` (three). Each statement was TRUE when written; nothing read them against the tree, so
    the correction was left to whoever next noticed.

    So the pin is over the RECORD, not over the sentence's arithmetic: every job whose static
    `runs-on:` names a pool-only label must be named, TOGETHER with its workflow file, inside one of
    the page's `**OVERRIDES:**` departure blocks. A new pin is then either recorded where the next
    lane reads it or it reds here — which is the whole of the `OVERRIDES:` rule, made executable.

    Non-vacuity (measured at head `439f408d1971`, where the two workflows are already pooled but
    the record is not): delete the "Residual: the two #13596 housekeeping pins" departure block and
    this reds naming BOTH `closes-coherence.yml::closes-coherence` and
    `redis-guard.yml::redis-guard`. Revert the two `runs-on:` values instead and it is green — the
    defect it pins is the unrecorded pin, which only exists while both halves are in the tree, so
    the `assert pins` arm below keeps an empty scan from passing as agreement.

    WHAT THIS DOES NOT CHECK, stated so a green run is not over-read (review, 2026-11-18):

    * **Attribution.** The rule is "both names occur in a departure record", not "this record
      attributes THIS job to THIS file". A record that swapped the two jobs between their files
      stays green. Pairing them would need a heuristic over prose the page is free to reword, and a
      false RED here blocks a correct record — so attribution stays the reviewer's job, and the
      guard's job stays "an unrecorded pin cannot land silently".
    * **Which record.** Any departure block on the page satisfies it, so a passing mention inside
      an UNRELATED departure record also counts. Tightening that would mean pinning the page's
      section layout, which is the churn this pin exists to stop.
    """
    import yaml

    runbook = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text()
    # A departure block is one PARAGRAPH that OPENS with the marker — the page writes the
    # justification across several wrapped lines, so splitting on a blank line is what keeps a block
    # whole. ⛔ `**OVERRIDES:**` also appears MID-SENTENCE in prose this page carries (a reference
    # bullet quoting the marker, `:566`): a paragraph merely CONTAINING the marker is not a departure
    # record, and letting one count meant a pin named inside that prose read as recorded. A leading
    # blockquote marker (`> **OVERRIDES:** …`) is still a record — that is how the page quotes the
    # version-pin suspension.
    def _opens_with_marker(paragraph: str) -> bool:
        return paragraph.lstrip().lstrip(">").lstrip().startswith("**OVERRIDES:**")

    blocks = [p for p in re.split(r"\n[ \t]*\n", runbook) if _opens_with_marker(p)]
    assert blocks, (
        "the runbook carries no `**OVERRIDES:**` departure block at all — every POOL-ONLY pin on "
        "this page is then unrecorded, and this pin has nothing to check them against"
    )

    wf_dir = REPO_ROOT / ".github" / "workflows"
    # The pool's OWN labels: `self-hosted` and the custom arch markers, which no GitHub-hosted
    # runner carries (`tests/test_runner_tool_contract.py::_POOL_ONLY_LABEL` is the sibling).
    pool_only = re.compile(r"(?<![\w-])self-hosted(?:-(?:x64|arm64))?(?![\w-])", re.IGNORECASE)
    pins: list[str] = []
    for path in sorted([*wf_dir.glob("*.yml"), *wf_dir.glob("*.yaml")]):
        workflow = yaml.safe_load(path.read_text()) or {}
        for job, body in (workflow.get("jobs") or {}).items():
            if not isinstance(body, dict) or "runs-on" not in body:
                continue
            value = body["runs-on"]
            labels = value.get("labels") if isinstance(value, dict) else value
            if labels is None:  # a `group:` with no `labels:` names no static label — skipped, as
                continue  # the extractor's `group:`-only arm does (it is a report, not a refusal)
            labels = [labels] if isinstance(labels, str) else labels
            if any(pool_only.search(str(m)) for m in labels):
                pins.append(f"{path.name}::{job}")

    assert pins, (
        "no workflow pins a POOL-ONLY label any more, so this pin checks nothing — if the #10237 "
        "canary and the #13596 housekeeping pins were all removed, delete this pin in the same "
        "change rather than leaving a green scan over an empty population"
    )

    def _recorded(block: str, pin: str) -> bool:
        r"""Does ONE departure block name BOTH halves of this pin, each as a NAME?

        ⛔ A raw substring test makes one leg IMPLIED by the other wherever a name is a substring of
        a sibling name, and the tree has both shapes live:

        * JOB inside its own FILE — `closes-coherence` ⊂ `closes-coherence.yml`, `redis-guard` ⊂
          `redis-guard.yml`: the two pins this pin exists for. A block naming ONLY the files read as
          recorded, and so did a block naming a job that does not exist.
        * FILE inside a LONGER FILE — `ci.yml` ⊂ `python-ci.yml`: a block naming only
          `python-ci.yml` read as recording `ci.yml::repo-harnesses`, the #10237 canary's pin.

        So BOTH halves are matched on `[\w.-]` boundaries: the occurrence inside `<name>.yml` does
        not count, while ``` `closes-coherence` job ``` and `(`ci.yml:1623`)` do.
        """
        workflow, job = pin.split("::")
        return all(
            re.search(rf"(?<![\w.-]){re.escape(part)}(?![\w.-])", block) is not None
            for part in (workflow, job)
        )

    unrecorded = [pin for pin in pins if not any(_recorded(block, pin) for block in blocks)]
    assert not unrecorded, (
        "a job is pinned to a POOL-ONLY label with no recorded departure: " + ", ".join(unrecorded)
        + ". Add an `**OVERRIDES:**` departure block to `docs/ops/ci-runner-x64.md` naming the "
        "workflow and the job, its measured premise and its accepted WAIT (no hosted half), and "
        "carry the same line on the issue/decision comment the next lane reads — a pin with no "
        "record reads identically to an accident of history."
    )


def test_the_pool_split_rows_are_counted_and_named_in_the_departure_record(monkeypatch):
    r"""⛔ THE ONLY REQUIRED LEGS ON THE POOL ARE ROUTED BY A DYNAMIC MATRIX, SO NO STATIC SCAN SEES THEM (#10237).

    The pin above scans workflow FILES for a static `runs-on:` naming a pool-only label. The
    `pool-split` departure is not written in a workflow at all: `python-ci.yml`'s `test` job is
    `runs-on: ${{ fromJSON(matrix.runner) }}`, and the label lives in the row the SELECTOR emits
    (`tools/ci_selection.py::fast_shard_runner`). So a static scan returns zero pool rows there by
    construction — and the five REQUIRED legs that actually carry a POOL-ONLY label, with no
    GitHub-hosted half, were recorded in prose that nothing compared against the selector.

    MEASURED 2026-11-27, which is why this is a test and not a note. `CI_SHARD_ROUTING=pool-split`
    is SET in this repo's actions variables (2026-11-18), so the split is LIVE — and the runbook
    said, in four places, "4 of 9", "those four legs", "no required leg is pinned to the pool".
    `fast_shards` is 11 now, so the derived set is `(b)`, `(d)`, `(f)`, `(h)`, `(j)`: **`test (j)`
    had joined the pool-routed set with no record at all**, and run `45969747799` shows it there. The
    page had already been corrected once for exactly this drift (#13596, the test above), on the
    STATIC half; the dynamic half had no guard and drifted again.

    So both axes are pinned against the derivation, not against the sentence's arithmetic:

      * every `PIN on N of M required legs` statement on the page must agree with the selector's own
        counts, so a shard-count change cannot move a required leg onto the class with no hosted half
        while the page keeps quoting the old denominator;
      * every derived pool row's shard letter must be NAMED inside a `**OVERRIDES:**` departure block
        that mentions `pool-split`, so the leg is at least recorded where the next lane reads it.

    ⛔ WHAT THIS DOES NOT CHECK, stated so a green run is not over-read:

      * **The MODE.** `CI_SHARD_ROUTING` is a repo VARIABLE — Actions settings, not the checkout — so
        no test here can read whether the split is engaged. Only the ship default is in the tree. A
        lane that needs the live state must read it (`gh api …/actions/variables`); the EOF section of
        the runbook records one such measurement and its date rather than claiming to derive it.
      * **Attribution.** As in the test above, the rule is "this letter is named in a pool-split block",
        not "this block attributes this shard correctly".
      * **Whether the pool can finish a leg inside its budget.** That is a runtime property; the
        measured kill on a loaded box is recorded in the runbook's EOF section, not pinned here.
    """
    from tools.ci_selection import (
        FOLD_RUNNER_ENV,
        PR_LABELS_ENV,
        SHARD_ROUTING_POOL_SPLIT,
        SHARD_RUNNER_X64,
        fast_matrix_include,
        load_manifest,
        push_legs,
    )

    # The fold class is an independent override of `runner` (#10897) — clear it so this pin measures
    # the ROUTING and not whatever the ambient box happens to carry.
    monkeypatch.delenv(FOLD_RUNNER_ENV, raising=False)
    monkeypatch.delenv(PR_LABELS_ENV, raising=False)

    runbook = (REPO_ROOT / "docs" / "ops" / "ci-runner-x64.md").read_text()
    shards = push_legs(load_manifest())["shards"]
    inc = fast_matrix_include(shards, routing=SHARD_ROUTING_POOL_SPLIT)["include"]
    assert inc, "the real config emits no fast shards — nothing to route"
    pool = [e["half"] for e in inc if json.loads(e["runner"]) == SHARD_RUNNER_X64]
    assert pool, (
        "the opt-in split routes NO row to the pool, so this pin checks nothing — if "
        "`fast_shard_runner` was retired, delete this pin in the same change rather than leaving a "
        "green scan over an empty population"
    )
    assert len(pool) < len(inc), (
        f"every row is pool-routed ({', '.join(pool)}) — the canary producer must stay on the "
        "hosted label or the canary streak becomes a comparison of runner classes (#6897)"
    )

    # (1) every count the page states agrees with the derivation.
    counts = re.findall(r"PIN on (\d+) of (\d+) required legs", runbook)
    assert counts, (
        "`docs/ops/ci-runner-x64.md` no longer states the split's cost in the form "
        "`PIN on N of M required legs`, so there is no arithmetic to check — restore the wording "
        "or rewrite this pin, but do not leave the count unguarded"
    )
    for declared_pool, declared_total in counts:
        assert (int(declared_pool), int(declared_total)) == (len(pool), len(inc)), (
            f"the runbook says the pool-split is a PIN on {declared_pool} of {declared_total} "
            f"required legs; the selector derives {len(pool)} of {len(inc)} "
            f"({', '.join(pool)}). A shard-count change moves a REQUIRED leg onto the class with no "
            "hosted half — record it, do not inherit it."
        )

    # (2) every derived pool row is NAMED in a pool-split departure block.
    def _opens_with_marker(paragraph: str) -> bool:
        return paragraph.lstrip().lstrip(">").lstrip().startswith("**OVERRIDES:**")

    blocks = [p for p in re.split(r"\n[ \t]*\n", runbook) if _opens_with_marker(p)]
    pool_blocks = [b for b in blocks if "pool-split" in b]
    assert pool_blocks, (
        "no `**OVERRIDES:**` departure block on the runbook mentions `pool-split` — the departure "
        "then has no record at all and this pin has nothing to check it against"
    )
    named: set[str] = set()
    for block in pool_blocks:
        named |= set(re.findall(r"\(([a-z])\)", block))
    missing = [half for half in pool if half not in named]
    assert not missing, (
        "a REQUIRED fast shard is routed to a POOL-ONLY label with no recorded departure: "
        + ", ".join(f"test ({h})" for h in missing)
        + ". The pool-split block in `docs/ops/ci-runner-x64.md` must NAME it beside the others — a "
        "required leg with no hosted half is a merge stop while the pool is down, and a routing "
        "change that lands without that sentence reads as an accident of history."
    )


# ── 9. the unit's survival drop-in: a death is retried, and one unit's memory is bounded (#13774) ──
def _dropin_env(
    tmp_path: Path, *, unit_present: bool, unit_user: str | None = None, **extra: str
) -> dict[str, str]:
    """An INSTALL-mode env whose unit directory is hermetic and whose `sudo`/`systemctl` are stubs.

    `sudo` LOGS its argv and then EXECs it, so a `sudo install -D` really creates the file — a no-op
    stub would make every arm about "did the drop-in get written" vacuous. `systemctl` is stubbed on
    PATH for the same reason: the sudo stub would otherwise exec the REAL `systemctl daemon-reload`
    against this host's units.

    The `unit_present` CREATES the unit file (the already-installed branch every live box takes); without
    it the installer takes its fresh-install path and runs `svc.sh install`. It used to be a dead
    parameter — declared, passed by all nine call sites and never read — so the flag advertised a
    distinction the fixture did not make and no mutant of it could red anything.

    `unit_user` is what `systemctl show -p User --value` ANSWERS (`None` = the historical silent stub,
    which the installer reads as "unit not loaded"). The installer gates its `chown`/`chmod` half on
    the unit's ACTUAL `User=`, so with the silent stub no arm expressed the "already runs as
    `$SERVICE_USER`" branch and that half was pinned by nothing (an arm can also re-stub).

    ⛔ THIS FIXTURE MUST NOT DEPEND ON THE HOST, and the file's header requires it. `_env` pins the
    sizing knobs, `_NEUTRAL_HEADROOM` pins the three HEADROOM readings this fixture used to inherit
    (arch via `uname -m`, the core count via `nproc`, and `MemAvailable`), so the eight install-mode
    arms cannot red on an `aarch64` or <4-core host — which is what the ARM64 fallback pool is.

    ⛔ `CI_RUNNER_MEM_PER_RUNNER_GB` IS PINNED TO A NON-ZERO VALUE HERE, and that is not cosmetic:
    the file-wide `_NEUTRAL_HEADROOM` sets it to `0`, which the installer must read as "no memory
    sizing" and therefore OMIT `MemoryMax=` (systemd 255 reads `0G` as UNSET, so an omission and a
    written `0G` are the same runtime state — the omission just does not claim a bound). Leaving the
    headroom value in place would make the
    "six keys" assertions unpassable by construction, and the tempting repair — relaxing them to five
    — would delete the only evidence that a bound is written at all. The sentinel has its own arm.
    """
    bin_dir = tmp_path / "bin"
    _stub_tool(bin_dir, "sudo", f'printf "%s\\n" "$*" >> {tmp_path / "sudo.log"}\nexec "$@"')
    # ⛔ `-p User --value` IS ANSWERED WHEN `unit_user` IS GIVEN — a silent stub is "unit not loaded",
    # which is a DIFFERENT branch, and conflating the two is what left the chmod/chown half unpinned.
    show_user = (
        "case \"$*\" in *\"-p User\"*)"
        f' printf "%s\\n" {shlex.quote(unit_user)} ;; esac' if unit_user is not None else ""
    )
    _stub_tool(
        bin_dir,
        "systemctl",
        f'printf "%s\\n" "$*" >> {tmp_path / "systemctl.log"}\n{show_user}\nexit 0',
    )
    _stub_tool(bin_dir, "gh", 'echo "tok"')
    # ⛔ THE ACCOUNT OPERATIONS ARE STUBBED FOR EXACTLY THE REASON `systemctl` IS (#15267 B1): this
    # fixture runs the REAL install path as an unprivileged test user, and a real `useradd`/`chown`
    # would either fail (reding every arm for a reason unrelated to the arm) or MUTATE the box the
    # tests run on. The `sudo` stub EXECs its argv, so these are found on PATH and exit 0 — and they
    # are found only here, which keeps the developer's account database out of the test.
    for _tool in ("useradd", "groupadd", "usermod", "chown"):
        _stub_tool(bin_dir, _tool, "exit 0")
    # ⛔ `getent` SAYS "NO SUCH GROUP" HERE, for the same host-independence reason (#15407): the
    # installer ensures the service GROUP before `useradd -g`, so without this the arms would depend
    # on whether a `ci-runner` group happens to exist on the test host — and on a dev box `getent`
    # does not exist at all, which would silently take the "absent" path for a reason of its own.
    _stub_tool(bin_dir, "getent", "exit 1")
    # ⛔ `id` IS STUBBED TOO, AND THIS IS THE HOST-INDEPENDENCE HALF (#15267 B1). The installer
    # branches on `id -un` (the invoking login user) and on `id -u "$SERVICE_USER"` ("does the
    # account exist already?"), so without this the arms depend on the TEST HOST's account
    # database. That is not hypothetical: after the staged rollout this PR documents, the pool
    # boxes — where this suite runs — HAVE a `ci-runner` account, and the "would create it" /
    # "nothing is created" assertions would flip for a reason unrelated to the product. The shim
    # keeps `id -un` honest (the real invoking user, so the login-user refusal still exercises)
    # and makes every other name provably absent.
    _real_id = shutil.which("id") or "/usr/bin/id"
    _stub_tool(
        bin_dir,
        "id",
        f'REAL_ID="{_real_id}"\n'
        'case "$1" in\n'
        '  -un) exec "$REAL_ID" -un ;;\n'
        '  -u)\n'
        '    if [ "$2" = "$("$REAL_ID" -un)" ]; then exec "$REAL_ID" -u "$2"; fi\n'
        '    exit 1 ;;\n'
        '  *) exec "$REAL_ID" "$@" ;;\n'
        'esac',
    )
    
    if not _gnu_install():
        _stub_tool(bin_dir, "install", _INSTALL_D_SHIM)
    unit_dir = tmp_path / "systemd"
    unit_dir.mkdir(exist_ok=True)
    if unit_present:
        (unit_dir / _unit_for()).write_text("[Unit]\nDescription=x\n")
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    (base / ".runner").write_text("{}\n")          # configured already: no download, no token
    # the caller may OVERRIDE the sizing unit (the `0` sentinel arm does exactly that)
    kwargs = {"CI_RUNNER_MEM_PER_RUNNER_GB": "2", **extra}
    return _env(
        base,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        CI_RUNNER_UNIT_DIR=str(unit_dir),
        CI_RUNNER_ARCH="x86_64",
        CI_RUNNER_NCPU="16",
        **kwargs,
    )


def _svc_stub(runner_dir: Path, unit_dir: Path, unit: str, *, log: Path) -> None:
    """A `svc.sh` that records its argv and, on `install`, writes the unit file like the real one."""
    body = (
        f'printf "svc.sh %s\\n" "$1" >> {log}\n'
        'case "$1" in\n'
        f'  install) mkdir -p {unit_dir} && printf "[Unit]\\nDescription=x\\n" > {unit_dir / unit} ;;\n'
        'esac\n'
        'exit 0'
    )
    _stub_tool(runner_dir, "svc.sh", body)


def _unit_for(name: str = "pi-runner-x64-1") -> str:
    return f"actions.runner.daniel-ospina-tortoise.{name}.service"


def _section_of(text: str, key: str) -> str:
    """The `[Section]` a key sits under — the only way to catch the `[Unit]`-vs-`[Service]` trap."""
    section = ""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s
        elif s.startswith(f"{key}="):
            return section
    raise AssertionError(f"{key}= is not in the drop-in at all:\n{text}")


def test_install_writes_the_restart_and_memory_dropin_with_its_keys_in_the_right_sections(tmp_path: Path):
    """`svc.sh install` writes a unit with NO `Restart=` (systemd default: `no`), so a runner that dies
    for any reason but a clean 0 never comes back. The installer must add a drop-in carrying all six
    keys — and the two START-LIMIT keys must sit under `[Unit]`, because under `[Service]` systemd
    applies the burst and SILENTLY ignores the interval, leaving the 10 s default window: a guard that
    reads as configured and is not (measured on this fleet's boxes).

    Non-vacuity: with the drop-in writer deleted, the file does not exist and this test reds at the
    existence assertion before reaching the keys.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    _svc_stub(Path(env["CI_RUNNER_BASE"]), unit_dir, unit, log=tmp_path / "sudo.log")

    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 0, f"install must succeed, got {r.returncode}: {r.stderr}"

    dropin = unit_dir / f"{unit}.d" / "10-restart-and-memory.conf"
    assert dropin.is_file(), f"no drop-in written — the runner's death is unrecoverable: {r.stderr}"
    text = dropin.read_text()

    for key, value in (
        ("Restart", "on-failure"),
        ("RestartSec", "30s"),
        ("OOMPolicy", "stop"),
        ("MemoryMax", "8G"),
        ("StartLimitIntervalSec", "1h"),
        ("StartLimitBurst", "20"),
    ):
        assert f"{key}={value}" in text, f"{key}={value} missing from the drop-in:\n{text}"

    # ⛔ POSITION, NOT PRESENCE. `StartLimitIntervalSec` under `[Service]` is silently ignored.
    assert _section_of(text, "StartLimitIntervalSec") == "[Unit]", text
    assert _section_of(text, "StartLimitBurst") == "[Unit]", text
    for key in ("Restart", "RestartSec", "OOMPolicy", "MemoryMax"):
        assert _section_of(text, key) == "[Service]", (key, text)

    # and systemd must be told to read it
    assert "daemon-reload" in (tmp_path / "systemctl.log").read_text(), "the drop-in is written but systemd never reloaded"


def test_the_dropin_is_written_for_an_already_installed_unit_and_before_start(tmp_path: Path):
    """THE BRANCH THIS FLEET ACTUALLY TAKES. Every box's units already exist, so
    `if [ ! -f "$UNIT_DIR/$(unit_for …)" ]` is false and `svc.sh install` never runs. If the write sits
    INSIDE that guard, the drop-in is never written on any existing box — and a negative-only assertion
    ("nothing was restarted") would not notice.

    Also pins the ORDER: the drop-in must exist before `svc.sh start`, so a fresh unit's first start
    already carries the keys (no restart is performed to apply them).
    """
    env = _dropin_env(tmp_path, unit_present=True)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    # ⛔ THE UNIT FILE IS THE FIXTURE'S, NOT THIS TEST'S: `unit_present=True` creates it, so the flag is
    # load-bearing here rather than a second copy of a line the caller writes. If that ever stops
    # happening the installer takes its fresh path, `svc.sh install` appears in the log below, and this
    # arm reds — which is the mutation row the parameter previously could not produce.
    assert (unit_dir / unit).is_file(), "unit_present=True must have created the installed unit"
    _svc_stub(Path(env["CI_RUNNER_BASE"]), unit_dir, unit, log=tmp_path / "sudo.log")

    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 0, f"install must succeed, got {r.returncode}: {r.stderr}"
    assert (unit_dir / f"{unit}.d" / "10-restart-and-memory.conf").is_file(), (
        "the drop-in was NOT written for an already-installed unit — this is the branch every existing "
        f"box takes, so the fix would be inert fleet-wide: {tmp_path / 'sudo.log'}"
    )
    log = (tmp_path / "sudo.log").read_text()
    assert "svc.sh install" not in log, f"svc.sh install must be SKIPPED when the unit exists:\n{log}"
    order = [ln for ln in log.splitlines() if "install -D" in ln or "svc.sh start" in ln]
    assert len(order) >= 2, f"expected the drop-in write and the start in the log:\n{log}"
    assert "install -D" in order[0], f"the drop-in must be written BEFORE svc.sh start:\n{log}"
    # ⛔ NOT a bare substring check: the drop-in's own FILENAME carries `restart`, so "restart" appears
    # in the install line by design. What must never appear is a restart/stop COMMAND.
    assert not [ln for ln in log.splitlines() if re.search(r"(systemctl|svc\.sh)\s+(restart|stop)\b", ln)], (
        f"installing must never restart or stop a serving runner:\n{log}"
    )


def test_the_work_dir_mode_is_set_on_the_branch_that_actually_sets_it(tmp_path: Path):
    """`_work` at 0700 ON AN ALREADY-INSTALLED BOX — the only path that ever sets it.

    The drop-in's `mkdir -p -m 700` is pinned by the source fragment test, but `-m` applies
    only when `-p` CREATES the directory: for an existing `_work` the mode comes from this
    `chmod` on a MATCHED box (MISMATCHED is left alone, WARNING says so), and 0700 is the property the runbook sells ("writable by the
    service user and nobody else"). With `chmod 700` mutated to `755` every arm used to stay
    green, because no `unit_present=True` fixture ever answered the unit's `User=` and so the
    whole `chown`/`chmod` block was skipped. Non-vacuity: mutate `700` -> `755` here and this
    arm reds.
    """
    env = _dropin_env(tmp_path, unit_present=True, unit_user="ci-runner")
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    _svc_stub(Path(env["CI_RUNNER_BASE"]), unit_dir, unit, log=tmp_path / "sudo.log")
    # ⛔ THE DIRECTORY MUST ALREADY EXIST — that is the state `mkdir -m` cannot correct, and the
    # reason this line has to exist at all.
    (Path(env["CI_RUNNER_BASE"]) / "_work").mkdir()

    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 0, f"install must succeed, got {r.returncode}: {r.stderr}"
    log = (tmp_path / "sudo.log").read_text()
    assert f"chmod 700 {env['CI_RUNNER_BASE']}/_work" in log, (
        "`_work` was not restricted to 0700 on a box whose unit already runs as the service "
        f"user — a job's checkout stays writable by any other identity:\n{log}"
    )
    assert "chmod 755" not in log, f"`_work` was WIDENED:\n{log}"


def test_status_reports_the_units_actual_User_not_the_one_a_rerun_would_request(tmp_path: Path):
    """B1's ACCEPTANCE CRITERION: `--status` prints systemd's own `User=`, never `--user`'s.

    The ISSUE's step 3 is "`--status` shows the new `User=`" (the runbook's step 4 proves it), so this line is the
    PROOF the migration happened. Re-deriving it from the requested `--user` would answer a
    different question (what the next install would set) and would stay green on a box where
    the migration never ran — with several arms red-green on nothing. Non-vacuity: replace
    `run_user="$(systemctl show -p User --value …)"` with `run_user="$SERVICE_USER"` and this
    arm reds; the three cases below also pin the EMPTY answer as `<unset>` rather than a blank,
    which is the state of a unit that sets no `User=` at all.
    """
    covered = "jobs:\n  a:\n    runs-on: ubuntu-latest\n    steps: []\n"
    for answer, expected in (
        ("the-old-login-user", "user=the-old-login-user"),
        ("ci-runner", "user=ci-runner"),
        ("", "user=<unset>"),
    ):
        case = tmp_path / (answer or "unset")
        case.mkdir()
        gh_dir = _stub_gh(case / "gh", "r1\tubuntu-latest")
        bin_dir = case / "bin"
        _stub_tool(
            bin_dir,
            "systemctl",
            f'printf "%s\\n" "$*" >> {case / "systemctl.log"}\n'
            f'case "$*" in *"-p User"*) printf "%s\\n" {shlex.quote(answer)} ;; esac\n'
            "exit 0",
        )
        repo = _repo_with_workflows(case, covered)
        base = case / "base"
        base.mkdir()
        (base / ".runner").write_text('{"agentName": "pi-runner-x64-1"}\n')
        env = _env(base, PATH=f"{gh_dir}:{bin_dir}:{os.environ['PATH']}")

        r = _run("--status", env=env, cwd=repo)
        assert r.returncode == 0, (answer, r.returncode, r.stderr)
        # ⛔ `say` writes to STDERR (the sibling `--status` arms assert the coverage line there), so
        # reading stdout would have been a test that passes on its own fixture and measures nothing.
        assert expected in r.stderr, (
            f"`--status` did not report systemd's own User= ({answer!r}) — the rollout step "
            f"that proves the migration has no observable: {expected!r} not in {r.stderr!r}"
        )


def test_the_dropin_write_is_idempotent_and_reloads_only_on_change(tmp_path: Path):
    """A pass that rewrites and reloads on every run churns systemd on a live box. The second run must
    find the file current (`cmp`) and skip both the install and the reload.

    Non-vacuity: replace the `cmp -s` guard with an unconditional write and the reload count becomes 2.
    """
    env = _dropin_env(tmp_path, unit_present=True)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    (unit_dir / unit).write_text("[Unit]\nDescription=x\n")
    _svc_stub(Path(env["CI_RUNNER_BASE"]), unit_dir, unit, log=tmp_path / "sudo.log")

    for _ in range(2):
        r = _run("--count", "1", "--fallback", "off", env=env)
        assert r.returncode == 0, r.stderr
    reloads = [ln for ln in (tmp_path / "systemctl.log").read_text().splitlines() if "daemon-reload" in ln]
    assert len(reloads) == 1, f"expected exactly one daemon-reload over two identical runs, got {reloads}"
    installs = [ln for ln in (tmp_path / "sudo.log").read_text().splitlines() if "install -D" in ln]
    assert len(installs) == 1, f"the drop-in was re-installed although unchanged: {installs}"


def test_a_failing_dropin_write_exits_3_and_leaves_the_install_and_registration_intact(tmp_path: Path):
    """A half-applied change is worse than none: if the drop-in cannot be written the run must REPORT it
    (rc=3, an OPERATION failure) and must not deregister or delete anything.
    """
    env = _dropin_env(tmp_path, unit_present=True)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    (unit_dir / unit).write_text("[Unit]\nDescription=x\n")
    base = Path(env["CI_RUNNER_BASE"])
    _svc_stub(base, unit_dir, unit, log=tmp_path / "sudo.log")
    # make `install -D` fail the way a permission problem does
    _stub_tool(
        tmp_path / "bin",
        "sudo",
        f'printf "%s\\n" "$*" >> {tmp_path / "sudo.log"}\ncase "$*" in *"install -D"*) exit 1 ;; esac\nexec "$@"',
    )

    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 3, f"a failed drop-in write must be an OPERATION failure (rc=3), got {r.returncode}: {r.stderr}"
    assert (base / ".runner").exists(), "the install (and its registration) must be left intact"
    assert "drop-in" in r.stderr, f"the failure must name what failed: {r.stderr}"


def test_a_zero_sizing_unit_omits_memorymax_instead_of_writing_zero(tmp_path: Path):
    """⛔ `MEM_PER_RUNNER_GB=0` IS A REAL VALUE — the capacity gate reads it as "do not size from
    memory", and this file's own headroom dict pins it. `0 × factor = 0` must NOT become
    `MemoryMax=0G`, which LOOKS like a bound and is not: measured on systemd 255, `MemoryMax=0G` reads
    as UNSET (`MemoryMax: infinity`, cgroup `memory.max` = `max`). The runtime state would be the same
    either way; what differs is that a written `0G` tells every later reader (and every grep) that a
    bound was set. The key is OMITTED instead, so the file states plainly that none is.
    """
    env = _dropin_env(tmp_path, unit_present=True, CI_RUNNER_MEM_PER_RUNNER_GB="0")
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    (unit_dir / unit).write_text("[Unit]\nDescription=x\n")
    _svc_stub(Path(env["CI_RUNNER_BASE"]), unit_dir, unit, log=tmp_path / "sudo.log")

    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 0, r.stderr
    text = (unit_dir / f"{unit}.d" / "10-restart-and-memory.conf").read_text()
    assert "MemoryMax=" not in text, f"MemoryMax must be OMITTED for a zero sizing unit, not written as 0G:\n{text}"
    assert "Restart=on-failure" in text, "the restart keys are independent of the sizing unit"


def test_the_unit_value_knobs_refuse_values_systemd_would_silently_drop(tmp_path: Path):
    """An unvalidated bad value is the same class as a key in the wrong section: systemd DROPS a value it
    cannot parse, so the guard visibly disappears. Both refusals are exit 1 (usage), never a silent pass.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    bad_interval = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_START_LIMIT_INTERVAL": "banana"})
    assert bad_interval.returncode == 1, bad_interval.stderr
    assert "START_LIMIT_INTERVAL" in bad_interval.stderr, bad_interval.stderr
    bad_factor = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_MEM_MAX_FACTOR": "x"})
    assert bad_factor.returncode == 1, bad_factor.stderr
    assert "MEM_MAX_FACTOR" in bad_factor.stderr, bad_factor.stderr


def test_uninstall_removes_only_our_dropin_and_never_another_operators(tmp_path: Path):
    """The drop-in must go with the unit (a leftover silently governs a future unit of the same name),
    but the `.d` directory is SHARED: pi-cell-4 carries a hand-written `restart.conf` in exactly that
    directory which sorts AFTER `10-` and wins every shared key. So `rm -rf .d/` would delete another
    operator's work — our file goes, foreign files stay.
    """
    env = _uninstall_env(tmp_path)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    runner = _deregisterable(Path(env["CI_RUNNER_BASE"]))
    _stub_tool(runner, "svc.sh", "exit 0")
    (unit_dir / unit).write_text("[Unit]\nDescription=x\n")
    foreign = unit_dir / f"{unit}.d" / "restart.conf"
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text("[Service]\nRestart=on-failure\n")
    ours = unit_dir / f"{unit}.d" / "10-restart-and-memory.conf"
    ours.write_text("[Service]\nRestart=on-failure\n")

    r = _run("--uninstall", "--count", "1", env=env)
    assert r.returncode == 0, f"a clean uninstall must exit 0, got {r.returncode}: {r.stderr}"
    assert not ours.exists(), "our drop-in must be removed with the unit"
    assert foreign.exists(), "another operator's drop-in must SURVIVE our uninstall"


def test_uninstall_bails_out_without_svc_sh_and_leaves_the_live_dropin_alone(tmp_path: Path):
    """⛔ THE BAIL-OUT ARM MUST NOT TOUCH THE DROP-IN. It fires when the runner dir has no `svc.sh` AND
    the unit file is still installed, so it cannot deregister from here and exits 3 — and the unit is
    still INSTALLED, which means our `Restart=`/`StartLimit*`/`MemoryMax=` keys are live on a serving
    unit. Removing them here unbound that runner while printing only a warning. (Measured in an
    attested round: the teardown was on this arm and missing from the arm that completes.)
    """
    env = _uninstall_env(tmp_path)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    runner = _deregisterable(Path(env["CI_RUNNER_BASE"]))
    (runner / "config.sh").write_text("#!/bin/sh\nexit 0\n")  # no svc.sh on purpose
    (unit_dir / unit).write_text("[Unit]\nDescription=x\n")
    ours = unit_dir / f"{unit}.d" / "10-restart-and-memory.conf"
    ours.parent.mkdir(parents=True, exist_ok=True)
    ours.write_text("[Service]\nRestart=on-failure\n")

    r = _run("--uninstall", "--count", "1", env=env)
    assert r.returncode == 3, f"this arm cannot deregister, so it must report 3, got {r.returncode}"
    assert ours.exists(), (
        "our drop-in must SURVIVE here: the unit is still installed, so these keys are live on a "
        "serving runner — removing them would unbound it silently"
    )
    assert runner.exists(), "the runner dir must survive: it holds the only state a retry can use"
    out = r.stdout + r.stderr
    assert "10-restart-and-memory.conf" in out, (
        "the hand-removal hint must NAME our drop-in — the operator removes it, not this arm"
    )


def test_uninstall_that_completes_removes_the_dropin_of_the_unit_already_gone(tmp_path: Path):
    """⛔ THE PATH THAT ACTUALLY FINISHES. No `svc.sh` and NO unit file on disk: nothing to uninstall, so
    the run deregisters, deletes the runner dir and exits 0 — and it used to leave
    `10-restart-and-memory.conf` behind to govern a future unit of the same name. The arm that cannot
    finish was the one removing it; the arm that finishes was not, the inverse of `remove_unit_dropin`'s
    own invariant.
    """
    env = _uninstall_env(tmp_path)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    runner = _deregisterable(Path(env["CI_RUNNER_BASE"]))
    (runner / "config.sh").write_text("#!/bin/sh\nexit 0\n")  # no svc.sh
    ours = unit_dir / f"{unit}.d" / "10-restart-and-memory.conf"  # unit file absent on purpose
    ours.parent.mkdir(parents=True, exist_ok=True)
    ours.write_text("[Service]\nRestart=on-failure\n")
    foreign = ours.parent / "restart.conf"
    foreign.write_text("[Service]\nRestart=on-failure\n")

    r = _run("--uninstall", "--count", "1", env=env)
    assert r.returncode == 0, f"a completing uninstall must exit 0, got {r.returncode}: {r.stderr}"
    assert not runner.exists(), "the runner dir must be deleted on the completing path"
    assert not ours.exists(), (
        "our drop-in must go with the runner: its unit is already gone, so a survivor would silently "
        "govern a FUTURE unit of the same name"
    )
    assert foreign.exists(), "another operator's drop-in must still survive — the `.d` directory is shared"


def test_uninstall_on_a_target_with_no_dropin_directory_is_not_a_failure(tmp_path: Path):
    """rc=0 on a target that never had a `.d` directory — and the teardown is not even INVOKED.

    ⛔ THE rc=0 IS NOT THE GUARD'S DOING, and this arm used to assert NOTHING ELSE: `sudo rm -f` on an
    absent path exits 0 and NOTHING in the function lets the `rmdir` ENOENT become the status — the
    terminal `return 0` decides it — so deleting `[ -d "$UNIT_DIR/$unit.d" ] || return 0` left the old
    assertion GREEN, a proven-green mutant; and it stays GREEN with the `2>/dev/null || true` deleted
    too (measured: `set -uo pipefail` carries no `-e`, so the `|| true` is not what decides it). It
    pinned "uninstall exits 0", equally true before this PR when no drop-in code existed. What the
    guard buys is that a box with nothing of ours to remove runs no `sudo` and no `rmdir`, so THAT is
    asserted here (mutant: drop `[ -d ]` ⇒ both run, `rmdir.log` appears, the arm reds while rc is 0).
    """
    env = _uninstall_env(tmp_path)
    # `rmdir` stub: logs its argv and exits 1, exactly as the REAL one does on a missing directory.
    _stub_tool(
        tmp_path / "bin", "rmdir", f'printf "%s\\n" "$*" >> {tmp_path / "rmdir.log"}\nexit 1'
    )
    runner = _deregisterable(Path(env["CI_RUNNER_BASE"]))
    _stub_tool(runner, "svc.sh", "exit 0")
    (Path(env["CI_RUNNER_UNIT_DIR"]) / _unit_for()).write_text("[Unit]\nDescription=x\n")
    assert not (Path(env["CI_RUNNER_UNIT_DIR"]) / f"{_unit_for()}.d").exists()

    r = _run("--uninstall", "--count", "1", env=env)
    assert r.returncode == 0, f"no `.d` dir is not a failure: rc={r.returncode}: {r.stderr}"
    assert not (tmp_path / "rmdir.log").exists(), (
        "the teardown ran `rmdir` on a target that never had a `.d` directory — the "
        "`[ -d ] || return 0` guard is gone, and it is the guard (not the exit code) that this arm "
        f"exists to pin: {(tmp_path / 'rmdir.log').read_text()}"
    )
    sudo_log = tmp_path / "sudo.log"
    tried = [
        line
        for line in (sudo_log.read_text().splitlines() if sudo_log.exists() else [])
        if "10-restart-and-memory.conf" in line
    ]
    assert not tried, (
        f"the teardown tried to remove a drop-in that cannot exist on this target: {tried}"
    )


def test_a_dropin_that_cannot_be_removed_is_an_operation_failure_not_a_clean_uninstall(
    tmp_path: Path,
):
    """⛔ `remove_unit_dropin`'s FIRST `return 3` ARM IS LIVE CODE, AND NOTHING PINNED IT.

    The comment above that function used to claim that nothing there makes rc=3 reachable. That is
    true of the MISSING-`.d` path only — the function has four exit points, two of them `return 3` —
    and both callers turn those into rc=3 (`remove_unit_dropin "$unit" || rc=3`). No arm asserted
    either one, so a later fixer reading the blanket sentence could delete them as dead code, and a
    drop-in that cannot be removed would report a CLEAN uninstall (rc=0) while
    `10-restart-and-memory.conf` kept governing a future unit of the same name: fail-open on the
    destructive path, against this file's own EXIT contract (`3 OPERATION failed — … a failed
    systemd unit removal`).

    Non-vacuity (measured, one mutant at a time, guard present throughout): delete the WHOLE
    `|| { say "could not remove …"; return 3; }` clause on the `rm -f` line and this run still exits 3
    — the survival re-check below catches the file — but only the survival warning prints, so the
    `"could not remove"` assertion is the one that reds. Delete BOTH `return 3`s (the `say`s kept) and
    it falls through to `return 0` with the drop-in still on disk, so the `rc == 3` assertion reds.
    Deleting only the first `return 3` reds NOTHING — the survival re-check returns 3 anyway — which is
    exactly why the assertion is on the warning TEXT and not only on the exit code.
    """
    env = _uninstall_env(tmp_path)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    runner = _deregisterable(Path(env["CI_RUNNER_BASE"]))
    _stub_tool(runner, "svc.sh", "exit 0")
    (unit_dir / unit).write_text("[Unit]\nDescription=x\n")
    ours = unit_dir / f"{unit}.d" / "10-restart-and-memory.conf"
    ours.parent.mkdir(parents=True, exist_ok=True)
    ours.write_text("[Service]\nRestart=on-failure\n")
    # `sudo rm -f` on OUR drop-in fails the way a permission problem does; every other `sudo` argv
    # (svc.sh, `rm -rf` of the runner dir) passes through to the real command.
    _stub_tool(
        tmp_path / "bin",
        "sudo",
        f'printf "%s\\n" "$*" >> {tmp_path / "sudo.log"}\n'
        'case "$*" in *"rm -f"*10-restart-and-memory.conf*) exit 1 ;; esac\nexec "$@"',
    )

    r = _run("--uninstall", "--count", "1", env=env)
    assert r.returncode == 3, (
        "a drop-in that cannot be removed is an OPERATION failure (rc=3) — reporting 0 here tells "
        f"the operator the box is clean while the drop-in still governs the unit: {r.returncode}: "
        f"{r.stderr}"
    )
    assert ours.exists(), "the failing arm still left its file on disk, so it must survive and be reported"
    out = r.stdout + r.stderr
    assert "could not remove" in out and "10-restart-and-memory.conf" in out, (
        f"the failure must say which file it could not remove: {out}"
    )


def test_a_dropin_that_survives_removal_is_an_operation_failure_not_a_clean_uninstall(
    tmp_path: Path,
):
    """⛔ `remove_unit_dropin`'s SECOND `return 3` ARM — THE ONE THAT CATCHES A `rm` THAT LIED.

    `sudo rm -f` can exit 0 and still leave the file (a stub-shaped `sudo`, a wrapper that swallows
    the call, a read-only mount reported as success by a helper). The re-check `[ -e "$dropin" ]` is
    the only thing that turns that into a report instead of a clean uninstall, and — like its sibling
    above — no arm asserted it, so the blanket "nothing here makes rc=3 reachable" comment made it
    look deletable.

    Non-vacuity (measured): delete the `[ -e ] … return 3` line and this run exits 0 with the drop-in
    still on disk.
    """
    env = _uninstall_env(tmp_path)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    runner = _deregisterable(Path(env["CI_RUNNER_BASE"]))
    _stub_tool(runner, "svc.sh", "exit 0")
    (unit_dir / unit).write_text("[Unit]\nDescription=x\n")
    ours = unit_dir / f"{unit}.d" / "10-restart-and-memory.conf"
    ours.parent.mkdir(parents=True, exist_ok=True)
    ours.write_text("[Service]\nRestart=on-failure\n")
    # a `rm -f` that reports success and removes NOTHING — the exact shape the re-check exists for.
    _stub_tool(
        tmp_path / "bin",
        "sudo",
        f'printf "%s\\n" "$*" >> {tmp_path / "sudo.log"}\n'
        'case "$*" in *"rm -f"*10-restart-and-memory.conf*) exit 0 ;; esac\nexec "$@"',
    )

    r = _run("--uninstall", "--count", "1", env=env)
    assert r.returncode == 3, (
        "a drop-in that SURVIVED its removal must be reported as an OPERATION failure (rc=3), not "
        f"as a clean uninstall: {r.returncode}: {r.stderr}"
    )
    assert ours.exists(), "the fixture must leave the file in place — that is what the re-check sees"
    out = r.stdout + r.stderr
    assert "survived removal" in out and "10-restart-and-memory.conf" in out, (
        f"the surviving drop-in must be named so the operator can remove it by hand: {out}"
    )


def test_the_timespan_validator_refuses_trailing_junk_after_a_valid_suffix(tmp_path: Path):
    """⛔ A GLOB IS NOT A VALIDATION, and the first version of this validator proved it: `[0-9]*s` has an
    unanchored `*`, so `30sm`, `30secs` and `30mss` were all ADMITTED. systemd then drops the value
    ("Failed to parse sec value, ignoring: 30sm"), `RestartSec` falls back to its 100 ms default and
    `StartLimitBurst=20` burns out in ~2 seconds — parking the unit `failed` for the rest of
    `StartLimitIntervalSec`, which is the exact state the drop-in exists to prevent.

    Non-vacuity: restore the `[0-9]*s`-style glob list and every arm below becomes green on the buggy
    pattern while `systemd-analyze verify` still ignores the value.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    for bad in ("30sm", "30secs", "30mss", "30ss", "s30", "30"):
        r = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_RESTART_SEC": bad})
        assert r.returncode == 1, f"{bad!r} must be refused (exit 1), got {r.returncode}: {r.stderr}"
    for bad in ("30sm", "banana"):
        r = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_START_LIMIT_INTERVAL": bad})
        assert r.returncode == 1, f"interval {bad!r} must be refused, got {r.returncode}: {r.stderr}"
    # and the real suffixes still pass
    for good in ("30s", "1h", "5min", "500ms", "2d"):
        r = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_RESTART_SEC": good})
        assert r.returncode == 0, f"{good!r} must be accepted, got {r.returncode}: {r.stderr}"


def test_a_leading_zero_sizing_unit_still_derives_the_bound(tmp_path: Path):
    """⛔ `$(( 08 * 4 ))` IS AN OCTAL ERROR in bash: the digits-only validator accepts a leading zero, so
    the product silently came out EMPTY and the bound was dropped while the run reported success — a
    guard that reads as present and is not, which is this change's whole subject. `10#` forces base 10;
    this arm pins the arithmetic, not the string.

    ⛔ AND IT PINS THAT THE HEADROOM GATE **RAN**. The first version of this arm asserted `rc == 0`
    and nothing else, which distinguished nothing: on the PRE-FIX installer this run does not succeed
    at all — `$(( 1 * 08 + 0 ))` errors, `mem_need_gb` is left UNSET, and the next line references it
    under `set -u`, so the installer ABORTS with exit 1 (measured on bash 5.2.21; the sibling arm
    below pins that abort). So the old arm was green for a reason it did not name — `10#` made the
    arithmetic work — and could not tell "the arithmetic is right" from "the run got this far".
    `headroom: cpu ok` is emitted only AFTER the memory gate has decided, so asserting it makes this
    arm's `rc == 0` a statement about the ARITHMETIC rather than about how far the script got.
    """
    env = _dropin_env(tmp_path, unit_present=True, CI_RUNNER_MEM_PER_RUNNER_GB="08")
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    _svc_stub(Path(env["CI_RUNNER_BASE"]), unit_dir, unit, log=tmp_path / "sudo.log")

    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 0, r.stderr
    assert "headroom: cpu ok" in r.stderr, (
        "the run exited 0 without reaching the end of the headroom block — a gate inside it was "
        f"skipped, so this arm proves nothing about the `10#` arithmetic: {r.stderr}"
    )
    text = (unit_dir / f"{unit}.d" / "10-restart-and-memory.conf").read_text()
    assert "MemoryMax=32G" in text, f"08 x 4 must derive 32G, not vanish:\n{text}"


def test_a_leading_zero_sizing_unit_cannot_skip_the_memory_headroom_refusal(tmp_path: Path):
    """⛔ THE ABORT THE `08` ARM NEVER NAMED. `$(( 1 * 08 + 0 ))` is an arithmetic ERROR, so
    `mem_need_gb` is left UNSET and the next line's `"$mem_need_gb"` reference is a `set -u`
    violation — fatal in a non-interactive script. MEASURED on bash 5.2.21 with this file's own
    `set -uo pipefail`: the installer ABORTS with exit 1 and prints no `REFUSED:` line. So on a box
    with too little memory the headroom refusal this code calls "deliberate fail-closed" was never
    reached, and the caller was told **1** (usage) rather than 0 — a loud abort on the wrong code, not
    a silent pass. (Three earlier rounds recorded this as "silently skipped, run exited 0"; that is
    refuted, see the installer's validator comment.) Normalising every validated knob in base 10 in
    ONE place, before any consumer, closes the class.

    Non-vacuity (measured): against the pre-fix installer this exits 1 and the arm reds — it requires
    the GUARD refusal, exit 2.
    """
    env = _dropin_env(
        tmp_path,
        unit_present=False,
        CI_RUNNER_MEM_PER_RUNNER_GB="08",
        CI_RUNNER_MEM_AVAILABLE_GB="4",
    )
    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 2, (
        "a leading-zero sizing unit must not skip the memory refusal — 8G needed against 4G available "
        f"is a GUARD refusal (exit 2), got {r.returncode}: {r.stderr}"
    )
    assert "memory headroom" in r.stderr, f"the refusal must name memory, not something else: {r.stderr}"


def test_an_unreadable_memory_reading_is_refused_rather_than_sized_against(tmp_path: Path):
    """⛔ THIS LEG'S REFUSAL HAD NO ARM AT ALL, while TWO artifacts said it did.

    The installer's own comment says the `CI_RUNNER_MEM_AVAILABLE_GB` seam exists "for the same reason
    `CI_RUNNER_NCPU` is one: a live reading cannot be exercised from a test without it, and a reading
    that is not exercised is how this leg's refusal went untested while the other three each had an
    arm" — and the plan said "two arms pin it". Measured at the head this arm was written for: the
    seam was set to a NUMERIC value in every arm (`1024` file-wide, plus one leading-zero headroom
    case), so deleting the `''|*[!0-9]*` arm below redded NOTHING. A guard this change adds, described
    as the reason the seam exists, could be removed in silence — the "claim that reads as verified"
    class this whole PR is about.

    The refusal is a GUARD refusal (exit 2, `die`'s default), and it must name the reading rather than
    the headroom, so a caller can tell "this box cannot be MEASURED" from "this box is too small".

    ⛔ WHAT REMOVING IT ACTUALLY DOES — measured, after an earlier version of this docstring got it
    wrong. Deleting the three `case … esac` lines does NOT fail open: `mem_free_gb` is never an
    arithmetic operand, its only consumer is `[ "$mem_free_gb" -ge "$mem_need_gb" ]`, and bash
    reports `line N: [: banana: integer expression expected` and returns FALSE for a non-integer — so
    the `|| die` on the very next line still refuses, with exit 2:

        REFUSED: memory headroom: bananaG available against 2G needed for 1 runners (+0G reserve)

    So the guard's real value is the MESSAGE: without it the box still fails closed, but it reports a
    headroom comparison that was never computable as though the measurement had succeeded, and the
    string a fixer sees names the wrong fault. That is smaller than "a fail-open", and it is what this
    arm pins: the arm REDS on the message assertion, not on a return code. Stated explicitly because
    "`$(( ))` would coerce it to 0 and approve an unbounded install" was FALSE here, and a false
    mechanism in a failure message is the same class as a false citation.
    """
    env = _dropin_env(tmp_path, unit_present=False, CI_RUNNER_MEM_AVAILABLE_GB="banana")
    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 2, (
        f"an unreadable memory reading must be refused (exit 2), got {r.returncode}: {r.stderr}"
    )
    assert "cannot read available memory" in r.stderr, (
        "the refusal must name the UNREAD BOUND, not a headroom comparison that was never "
        f"computable — that is the whole difference this arm pins: {r.stderr}"
    )


def test_an_overflowing_bound_is_refused_rather_than_silently_dropped(tmp_path: Path):
    """A product that wraps negative would omit `MemoryMax=` and report success. The file's own rule is
    that a bound nobody can read is REFUSED (exit 1), never coerced into a number.
    """
    env = _dropin_env(tmp_path, unit_present=True)
    for bad in ("9223372036854775807", "18446744073709551617"):
        r = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_MEM_PER_RUNNER_GB": bad})
        assert r.returncode == 1, f"an overflowing bound must be refused, got {r.returncode}: {r.stderr}"
        # either guard may refuse it (the operand length bound fires first now) — what must NOT happen
        # is a silent success with a wrapped value
        assert "MEM_PER_RUNNER_GB" in r.stderr or "MemoryMax" in r.stderr, r.stderr


def test_the_count_is_rebuilt_in_base_10_too(tmp_path: Path):
    """⛔ `COUNT` WAS THE LAST VALUE OUTSIDE THE `10#` REBUILD, and it feeds FOUR headroom gates.

    The rebuild loop covered the sizing knobs and left the count out, so `--count 010` still
    entered arithmetic as OCTAL: `$(( 010 * 2 + 2 ))` is 18, while `seq 1 010` iterates TEN and
    the box needs 22 cores. Both readings are refused here (`16 < 18` and `16 < 22`), so the return
    code cannot tell them apart — the ASSERTION IS ON THE NUMBER THE GATE SIZED FOR: `10x2` and
    `= 22`, not `010x2` and `= 18`. Measured against the pre-fix installer: it prints `010x2` …
    `= 18`, so this arm reds on the message and on the octal reading, and on the memory gate the
    same defect lets a 24G need pass a 22G box while ten runners are installed (exit 0).
    """
    env = _dropin_env(tmp_path, unit_present=False, CI_RUNNER_FORKS_PER_RUNNER="0")
    r = _run("--count", "010", "--fallback", "off", env=env)
    assert r.returncode == 2, f"ten runners need 22 cores on a 16-core box: {r.returncode}: {r.stderr}"
    assert "10x2 cores + 2 reserved for agent lanes = 22" in r.stderr, (
        "the gate must size for TEN, not for octal EIGHT — the count has to be rebuilt in base 10 "
        f"before any consumer reads it: {r.stderr}"
    )


def test_a_bound_beyond_systemds_parse_range_is_refused(tmp_path: Path):
    """⛔ A PRODUCT THAT PARSES IN BASH CAN STILL BE ONE SYSTEMD DROPS.

    `MemoryMax=` is a uint64 of BYTES: systemd 255.4 refuses `17179869184G` with "Numerical result
    out of range" and IGNORES the key, which leaves the unit unbounded while the drop-in reads as a
    bound — the same deception the `0G` sentinel arm refuses. The operand length bound does not
    imply this ceiling: both operands may be nine digits, so the product reaches
    999999999 x 999999999 = 999999998000000001G.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    r = _run(
        "--count", "1", "--dry-run",
        env={**env, "CI_RUNNER_MEM_PER_RUNNER_GB": "999999999", "CI_RUNNER_MEM_MAX_FACTOR": "999999999"},
    )
    assert r.returncode == 1, (
        f"a MemoryMax systemd would ignore must be REFUSED (exit 1), got {r.returncode}: {r.stderr}"
    )
    assert "systemd" in r.stderr, f"the refusal must name systemd's parse limit: {r.stderr}"


def test_a_timespan_magnitude_systemd_cannot_parse_is_refused(tmp_path: Path):
    """⛔ THE SUFFIX WAS ONLY HALF THE PARSE. systemd accepts up to ~9.2e12 s (`9223372036855s` parses,
    `9223372036854776s` is "Numerical result out of range") and DROPS anything past it — which lands on
    `RestartSec`'s 100 ms default with `StartLimitBurst` burnt out, the same end state a bad suffix
    produced. A suffix check alone therefore still admits a value systemd ignores.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    # ⛔ ONE CEILING PER SUFFIX, because systemd's limit is on the RESULT: `999999999d` is nine digits
    # and is DROPPED, while `999999999h` parses. A flat digit bound let days, hours and minutes through.
    for bad in (
        "999999999999999999999s", "9223372036854776s", "12345678901234h",
        "999999999d", "9999999999h", "999999999999min", "99999999999999999ms",
    ):
        r = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_RESTART_SEC": bad})
        assert r.returncode == 1, f"{bad!r} is beyond what systemd can parse and must be refused, got {r.returncode}"
    for good in ("9223372036855s", "99999999d", "999999999h", "99999999999min", "30s", "1h"):
        r = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_RESTART_SEC": good})
        assert r.returncode == 0, f"{good!r} parses in systemd and must be accepted, got {r.returncode}: {r.stderr}"


def test_a_sizing_unit_that_would_wrap_is_refused_before_the_product(tmp_path: Path):
    """⛔ THE OVERFLOW GUARD ALONE WAS NOT ENOUGH: it refused only the wrap-to-NEGATIVE half, while a
    magnitude ≥ 2^64 wraps to a SMALL POSITIVE or to 0 — `$(( 10#18446744073709551617 * 4 ))` is `4`
    (a real, spurious 4 GB cap written onto a running job) and `$(( 10#36893488147419103232 * 4 ))` is
    `0` (the bound silently gone, guard silent because it tested the already-wrapped value). The length
    bound on the operands makes the wrap unreachable.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    for bad in ("18446744073709551617", "36893488147419103232", "9223372036854775807"):
        r = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_MEM_PER_RUNNER_GB": bad})
        assert r.returncode == 1, f"{bad!r} would wrap and must be refused, got {r.returncode}"
    for good in ("0", "2", "8", "16"):
        r = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_MEM_PER_RUNNER_GB": good})
        assert r.returncode == 0, f"{good!r} must be accepted, got {r.returncode}: {r.stderr}"


# ── 14. the pool's own identity and its sandbox (#15267 B1/B2/B3) ──────────────────────────────
# The exposure these pin: `svc.sh install` was given `${GITHUB_ACTOR:-cmux}` — the LOGIN user that
# ran the installer — so a pool job ran as the same account that holds this box's fleet checkouts,
# credentials and agent state. Each test below is one BEHAVIOUR, not one key:
#   B1  jobs run as a dedicated account, created once, and the login user is refused;
#   B2  the unit is sandboxed, with the runner dir as its only writable path, and `docker` (which is
#       root-equivalent and would make that sandbox decorative) is never granted implicitly;
#   B3  a (re)start cannot inherit the previous job's checkout.
def test_the_pool_runs_as_a_dedicated_service_user_and_never_as_the_login_user(tmp_path: Path):
    """`svc.sh install` gets the SERVICE USER — plus ownership of the dir the unit will run in.

    Non-vacuity: `$GITHUB_ACTOR` (the pre-#15267 argument, and the login user by default) appears
    nowhere in the argv the test reads, so restoring the old argument reds this.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    bin_dir = Path(env["PATH"].split(":")[0])
    _svc_stub(Path(env["CI_RUNNER_BASE"]), unit_dir, _unit_for(), log=tmp_path / "sudo.log")

    r = _run("--count", "1", "--fallback", "off", env={**env, "GITHUB_ACTOR": "the-login-user"})
    assert r.returncode == 0, f"install must succeed, got {r.returncode}: {r.stderr}"

    log = (tmp_path / "sudo.log").read_text()
    assert "svc.sh install ci-runner" in log, (
        f"the unit must be installed for the dedicated service user, not the invoking account:\n{log}"
    )
    assert "the-login-user" not in log, f"`$GITHUB_ACTOR` must play no part in the identity:\n{log}"
    assert f"chown -R ci-runner:ci-runner {env['CI_RUNNER_BASE']}" in log, (
        f"the runner dir must be handed to the service user (chown -R):\n{log}"
    )
    # ⛔ THE GROUP IS THE PRECONDITION, NOT `-U`: `chown -R svc:svc` needs a GROUP of that name to
    # exist, and `useradd -U` REFUSES when such a group already exists ("group … exists - if you
    # want to add this user to that group, use -g") — which is exactly the state a pre-fix repair
    # can leave behind. So the installer ensures the group, then hands it to `useradd -g`.
    # The check is a token SET, not the flag ORDER: a reordered equivalent argv is the same
    # behaviour, and pinning the order would red a harmless reflow (a shape pin).
    useradd_flags = {"--system", "-g", "--create-home", "/usr/sbin/nologin"}
    assert "groupadd --system ci-runner" in log, (
        f"the service GROUP must be ensured before `useradd -g` (the getent stub says it is absent):\n{log}"
    )
    argv = next(ln.split() for ln in log.splitlines() if ln.startswith("useradd "))
    assert useradd_flags <= set(argv) and argv[-1] == "ci-runner", (
        f"the account must be created as a system account with its own group (-g) and no login "
        f"shell, named last: {argv}\n{log}"
    )
    # …and the `--dry-run` narration must name the SAME command, or an operator planning a staged
    # rollout is told about an argv the install does not run (the account name is separately printed
    # on the same line, so the comparison is the flags), AND must say the restart clear keeps the
    # caches — the belief that it wiped them entirely is what let the #15407 P2 defect ship.
    planned = _run("--count", "1", "--dry-run", "--fallback", "off", env=env)
    assert planned.returncode == 0, planned.stderr
    echoed = planned.stderr[planned.stderr.index("useradd "):].splitlines()[0].split()
    assert useradd_flags <= {tok.rstrip(",") for tok in echoed}, (
        f"the dry-run narration must name the command the install actually runs ({sorted(useradd_flags)}):\n"
        f"{planned.stderr}"
    )
    assert "except the _actions/_tool caches" in planned.stderr, (
        "the dry-run plan must say the restart clear KEEPS the action cache and the toolcache:\n"
        f"{planned.stderr}"
    )

    # ⛔ AND THE ENSURE IS IDEMPOTENT — the half a REPAIR hits. On a box where the GROUP exists but
    # the account does not (a partial earlier run: group created, `useradd` failed; or an account
    # removed by hand) an unconditional `groupadd` exits 9 and the install dies before anything is
    # registered, so the repair re-run fails. `getent` answers PRESENT here and the privileged work
    # must be `useradd` alone.
    before = (tmp_path / "sudo.log").read_text()
    _stub_tool(bin_dir, "getent", "exit 0")
    again = _run("--count", "1", "--fallback", "off", env=env)
    assert again.returncode == 0, again.stderr
    tail = (tmp_path / "sudo.log").read_text()[len(before):]
    assert "useradd " in tail and "groupadd" not in tail, (
        f"an existing group must not be re-created — a second `groupadd` fails the install:\n{tail}"
    )


def test_a_reused_account_must_have_its_group_before_anything_is_downloaded(tmp_path: Path):
    """⛔ The REUSE branch's precondition is the GROUP, not the account's primary group (#15407 P3).

    `chown -R svc:svc` needs a group of that name to EXIST; it does not need `svc` to be the
    account's primary group. An account whose primary group is legitimately elsewhere (an
    admin-configured service account, an LDAP one) is therefore HEALTHY, and refusing it would
    block the very drop-in this change ships — a gate refusing a good box. What must be refused is
    the account-with-no-group shape, BEFORE anything privileged runs, because the chown that
    follows `config.sh` would otherwise fail with the runner already REGISTERED (a registered runner
    with no unit). GUARD (2): nothing was attempted. The healthy shape must still install.

    ⚠️ STATED LIMIT: this fixture pre-writes `.runner`, so the download/`config.sh` branch never runs
    here and no assertion below can WATCH it be skipped. What is measured is that NO privileged
    action at all ran (an empty `sudo` log — a refusal placed after the chown or after `svc.sh` reds
    it), plus the control-flow order `ensure_service_user` BEFORE the per-instance loop.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    bin_dir = Path(env["PATH"].split(":")[0])
    real_id = shutil.which("id") or "/usr/bin/id"

    def _account_exists_and_group(group_present: bool) -> None:
        """`id -u` says the account EXISTS; `getent group` is the precondition this arm sets."""
        _stub_tool(
            bin_dir,
            "id",
            f'REAL_ID="{real_id}"\n'
            'case "$1" in\n'
            '  -un) exec "$REAL_ID" -un ;;\n'
            '  -u) printf "%s\\n" 4242 ;;\n'
            '  *) exec "$REAL_ID" "$@" ;;\n'
            'esac',
        )
        _stub_tool(bin_dir, "getent", "exit 0" if group_present else "exit 1")

    _account_exists_and_group(False)                     # the damaged shape: account, no group
    refused = _run("--count", "1", "--fallback", "off", env=env)
    assert refused.returncode == 2, (
        f"an account with no group of its own name must be a GUARD refusal (2, nothing attempted), "
        f"got {refused.returncode}: {refused.stderr}"
    )
    assert "GROUP" in refused.stderr and "groupadd" in refused.stderr, (
        f"the refusal must name the misconfiguration AND the repair:\n{refused.stderr}"
    )
    sudo_log = tmp_path / "sudo.log"
    ran = sudo_log.read_text() if sudo_log.exists() else ""
    assert ran.strip() == "", (
        f"the refusal must come before ANY privileged action (download dir, chown, config.sh, "
        f"svc.sh) — sudo was asked to:\n{ran}"
    )

    _account_exists_and_group(True)                      # the healthy shape: reuse must proceed
    _svc_stub(
        Path(env["CI_RUNNER_BASE"]),
        Path(env["CI_RUNNER_UNIT_DIR"]),
        _unit_for(),
        log=tmp_path / "sudo.log",
    )
    ok = _run("--count", "1", "--fallback", "off", env=env)
    assert ok.returncode == 0, (
        f"an existing account whose group exists must still install, got {ok.returncode}: {ok.stderr}"
    )


def test_the_login_user_is_refused_unless_it_is_named_explicitly(tmp_path: Path):
    """Exit 2 BEFORE any mutation when `--user` is the invoking account; 1 for an unusable name.

    The distinction matters to a caller: 1 is "you typed the flag wrong", 2 is "this box would run
    jobs as the account that owns the fleet" — and neither may download, register or write a unit.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()

    refused = _run("--count", "1", "--dry-run", "--user", me, env=env)
    assert refused.returncode == 2, (
        f"installing as the login user must be a GUARD refusal (2), got {refused.returncode}: "
        f"{refused.stderr}"
    )
    assert me in refused.stderr and "pool jobs would run as the account" in refused.stderr, refused.stderr

    allowed = _run("--count", "1", "--dry-run", "--user", me, "--allow-login-user", env=env)
    assert allowed.returncode == 0, allowed.stderr
    assert "--allow-login-user" in allowed.stderr and "PARTIAL" in allowed.stderr, (
        f"--allow-login-user must say out loud what partial isolation means: {allowed.stderr}"
    )

    # A name useradd/systemd would not both accept is a USAGE error, and `root` is never acceptable.
    for bad in ("Root", "", "9lives", "has space", "root", "a.b"):
        r = _run("--count", "1", "--dry-run", "--user", bad, env=env)
        assert r.returncode == 1, f"--user {bad!r} must be a usage error (1), got {r.returncode}: {r.stderr}"

    # …and an unknown flag stays a usage error rather than being silently ignored.
    assert _run("--nonsense", env=env).returncode == 1


def test_the_unit_is_sandboxed_with_the_runner_dir_as_its_only_writable_path(tmp_path: Path):
    """The sandbox keys, and the ONE path it must be able to write.

    `ProtectSystem=strict` without a correct `ReadWritePaths=` is a runner that starts and dies, so
    the assertion is not "the key exists" but "the key names THIS box's runner dir".
    """
    env = _dropin_env(tmp_path, unit_present=False)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    _svc_stub(Path(env["CI_RUNNER_BASE"]), unit_dir, unit, log=tmp_path / "sudo.log")

    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 0, f"install must succeed, got {r.returncode}: {r.stderr}"
    text = (unit_dir / f"{unit}.d" / "10-restart-and-memory.conf").read_text()

    for key in (
        "NoNewPrivileges",
        "ProtectSystem",
        "ProtectHome",
        "PrivateTmp",
        "ProtectKernelTunables",
        "ProtectKernelModules",
        "ProtectControlGroups",
        "RestrictSUIDSGID",
        "RestrictRealtime",
        "RemoveIPC",
        "LockPersonality",
    ):
        assert _section_of(text, key) == "[Service]", f"{key}= is not a [Service] key of the drop-in:\n{text}"
    assert "ProtectSystem=strict" in text, text
    assert "ProtectHome=yes" in text, text
    assert f"ReadWritePaths={env['CI_RUNNER_BASE']} /tmp" in text, (
        f"the runner dir (and nothing else) must be writable under ProtectSystem=strict:\n{text}"
    )


def test_each_instances_dropin_names_its_own_dir_not_the_base():
    """`--count N` puts instance n in `<base>-n`, so `ReadWritePaths=` must name THAT dir.

    Under `ProtectSystem=strict` the named paths are the ONLY writable ones, so a drop-in naming
    `$BASE` leaves every instance but the first owning nothing: its `_work`/`_diag` are read-only,
    the `ExecStartPre` `rm -rf` fails on a non-empty `_work`, and the unit trips StartLimit.

    ⛔ `DEFAULT_COUNT` is 2 and the runbook installs `--count 2`, so `$BASE` was the BROKEN path on
    every box — and the count-1 arm above is blind to it, because instance 1 keeps the base dir
    (`$BASE == $rdir`). That asymmetry is exactly how this shipped: a variable typo in a file whose
    only drop-in test could not distinguish the two.

    Pinned at the SOURCE rather than by installing `--count 2`: this harness' stub runner has no
    executable `bin/Runner.Listener`, so a second instance's `config.sh` fails before any drop-in is
    written (measured — the arm fails with `cannot execute binary file`, not with a wrong path).
    A source pin asserts the same property without pretending to have exercised an install.
    """
    from pathlib import Path

    script = (Path(__file__).resolve().parent.parent
              / "tools" / "install-ci-runner-x64.sh").read_text()
    body = script[script.index("write_unit_dropin() {"):]
    body = body[:body.index('} >"$tmp"')]

    assert 'printf \'ReadWritePaths=%s /tmp\\n\' "$rdir"' in body, (
        "ReadWritePaths must be derived from the INSTANCE dir ($rdir), not the base ($BASE):\n"
        + "\n".join(line for line in body.splitlines() if "ReadWritePaths" in line)
    )
    assert '"$BASE"' not in body.split("ReadWritePaths")[1].splitlines()[0], (
        "the ReadWritePaths line names $BASE, which under --count N belongs to instance 1 only"
    )
    assert 'Environment=HOME=%s/home' in body, (
        "HOME must be redirected inside the unit: ProtectHome=yes hides the account's own home, "
        "so gh/uv cache writes would target a directory the unit cannot see"
    )
    assert "ExecStartPre=/bin/mkdir -p %s/home" in body, (
        "the redirected HOME must exist before ExecStart"
    )
    # ⛔ AND `_work` WITH IT: `find <dir>/_work` exits 1 when the directory is absent (measured),
    # and a non-zero `ExecStartPre` means the unit NEVER STARTS. A fresh box (or a cache-cleaned
    # one) has no `_work` yet — `config.sh` does not create it — so creating it first is what makes
    # the clear safe instead of a start-blocker. `mkdir -p` is a no-op on a populated `_work`, so
    # this does not weaken the clear.
    assert "ExecStartPre=/bin/mkdir -p %s/home" in body, (
        "the redirected HOME must exist before ExecStart"
    )
    assert "ExecStartPre=/bin/mkdir -p -m 700 %s/_work" in body, (
        "`_work` must be created before the `find` that clears it (on a fresh box the find exits 1 "
        "and a non-zero ExecStartPre stops the unit from starting), AND at 0700 — the installer's "
        "own `chmod 700` is gated on the dir existing, so a fresh box would otherwise get the "
        "unit's umask while the runbook states 0700"
    )


def test_a_restart_cannot_inherit_the_previous_jobs_checkout(tmp_path: Path):
    """`ExecStartPre` clears `_work` — and ONLY `_work`: `_actions`/`_tool` are caches (#15267 B3).

    A wipe of the caches would make every start pay a re-download, so the "clears `_work`" half and
    the "leaves the caches" half are the same assertion, checked against the REAL instance dir —
    and the cache half is BEHAVIOURAL: the command the drop-in carries is RUN over the layout a
    runner actually has on disk.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    unit_dir = Path(env["CI_RUNNER_UNIT_DIR"])
    unit = _unit_for()
    _svc_stub(Path(env["CI_RUNNER_BASE"]), unit_dir, unit, log=tmp_path / "sudo.log")

    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 0, f"install must succeed, got {r.returncode}: {r.stderr}"
    text = (unit_dir / f"{unit}.d" / "10-restart-and-memory.conf").read_text()

    clears = [ln for ln in text.splitlines() if ln.startswith("ExecStartPre=")]
    assert clears, f"no ExecStartPre in the drop-in, so a restart inherits the last checkout:\n{text}"
    # ⛔ THE CLEAR IS ASSERTED ON ITS OWN LINE, NOT OVER `clears` AS A WHOLE. The `mkdir -p` that
    # creates `_work` ALSO names it, so a substring test across every `ExecStartPre=` line was
    # satisfied by the mkdir alone — measured: deleting the `find … -exec rm -rf` left this arm
    # GREEN. Scoping to the clear restores the teeth; the mkdir is pinned separately above.
    clear = [ln for ln in clears if "find" in ln and "rm -rf" in ln]
    assert clear, (
        "no ExecStartPre actually CLEARS `_work` — the mkdir that creates it does not clear it, and "
        f"a restart would inherit the previous job's checkout:\n{text}"
    )
    joined = " ".join(clear)
    assert f"{env['CI_RUNNER_BASE']}/_work" in joined, (
        f"ExecStartPre must clear THIS instance's `_work` dir:\n{joined}"
    )
    # ⛔ THE CACHE HALF IS RUN, NOT GREPPED FOR. It used to assert the literal strings `_actions`
    # and `_tool` were ABSENT from the ExecStartPre text — which a command that DELETES them
    # satisfies, and did: both were wiped at every service start (every `Restart=on-failure`
    # included), so the next job re-downloaded every action and toolchain. The exclusions now sit
    # in the command as `! -name`, so the only honest question is what the command DOES.
    work = Path(env["CI_RUNNER_BASE"]) / "_work"
    checkout = work / "tortoise" / "tortoise"
    action_cache = work / "_actions" / "checkout"
    tool_cache = work / "_tool" / "node"
    for d in (checkout, action_cache, tool_cache):
        d.mkdir(parents=True, exist_ok=True)

    # EVERY `ExecStartPre=` RUNS, IN ORDER — exactly what systemd does at a start. Running only the
    # `find` would leave the "a SECOND ExecStartPre wipes the caches" mutant green, which is the
    # natural way someone implements "also clean the caches".
    for line in clears:
        cmd = line.split("=", 1)[1]
        ran = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True)
        assert ran.returncode == 0, (
            f"a non-zero ExecStartPre means the unit NEVER STARTS — got {ran.returncode} from `{cmd}`: "
            f"{ran.stderr}"
        )
    assert not (work / "tortoise").exists(), (
        f"a restart must not inherit the previous job's checkout — the ExecStartPre set left it in "
        f"place:\n{' '.join(clears)}"
    )
    assert action_cache.is_dir(), (
        "the ACTION cache (`_work/_actions`) must SURVIVE the clear — it is gone, so every service "
        "start (every `Restart=on-failure` restart) makes the next job re-download every action:"
        f"\n{' '.join(clears)}"
    )
    assert tool_cache.is_dir(), (
        "the toolcache (`_work/_tool`) must SURVIVE the clear — it is gone, so every service start "
        f"makes the next job re-download every toolchain:\n{' '.join(clears)}"
    )


def test_docker_is_never_granted_implicitly_and_says_so_when_it_is(tmp_path: Path):
    """`docker` group membership is ROOT-EQUIVALENT, so it is off by default and loud when asked for.

    `JOB_TOOLS` expects `docker`, which makes the implicit grant the tempting shortcut — and it
    would make every sandbox key above decorative on exactly the jobs that get it.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    _svc_stub(Path(env["CI_RUNNER_BASE"]), Path(env["CI_RUNNER_UNIT_DIR"]), _unit_for(), log=tmp_path / "sudo.log")

    plain = _run("--count", "1", "--dry-run", env=env)
    assert plain.returncode == 0, plain.stderr
    # ⚠️ NOT `"docker" not in stderr`: the installer also warns when the `docker` BINARY is absent
    # from PATH (#9018), which is a different sentence on a different subject. The claim here is
    # about the GROUP, so the assertion names the group.
    assert "docker group" not in plain.stderr and "usermod" not in plain.stderr, (
        f"no docker group may be granted without --allow-docker: {plain.stderr}"
    )

    asked = _run("--count", "1", "--dry-run", "--allow-docker", env=env)
    assert asked.returncode == 0, asked.stderr
    assert "docker group" in asked.stderr, asked.stderr
    assert "ROOT-EQUIVALENT" in asked.stderr and "PARTIAL" in asked.stderr, (
        f"--allow-docker must state the cost, not just the flag: {asked.stderr}"
    )

    # ⛔ AND THE GRANT PATH ITSELF, which a dry run never reaches. `ensure_service_user` is
    # skipped entirely under `--dry-run`, so neither assertion above can see an unconditional
    # `usermod` INSIDE it — the very edit that would grant root-equivalence to every fleet box.
    # Measured, which is why these two arms exist: making that `usermod` unconditional left the
    # WHOLE installer suite green (109 passed). The warning is top-level script code and the grant
    # sits inside `ensure_service_user`, so a test that reads only a dry run's stderr can only ever
    # test the warning — the grant is on a path that dry run never takes.
    real = _run("--count", "1", "--fallback", "off", env=env)
    assert real.returncode == 0, real.stderr
    real_log = (tmp_path / "sudo.log").read_text()
    assert "usermod -aG docker" not in real_log, (
        f"the docker group must never be granted without --allow-docker:\n{real_log}"
    )

    asked_real = _run("--count", "1", "--fallback", "off", "--allow-docker", env=env)
    assert asked_real.returncode == 0, asked_real.stderr
    asked_log = (tmp_path / "sudo.log").read_text()
    assert "usermod -aG docker ci-runner" in asked_log, (
        f"--allow-docker must actually JOIN the group, not merely warn about it:\n{asked_log}"
    )


def test_a_dry_run_reports_the_identity_and_mutates_nothing(tmp_path: Path):
    """`--dry-run` answers "which account will serve here" and creates NOTHING.

    This is rollout step 1 of the runbook, so the two halves are one behaviour: a plan that hides
    the identity is useless for the staged rollout, and a plan that mutates is not a plan.
    """
    env = _dropin_env(tmp_path, unit_present=False)
    r = _run("--count", "1", "--dry-run", "--user", "web-prod", env=env)
    assert r.returncode == 0, r.stderr
    assert "service user: web-prod" in r.stderr, f"the dry run must print the resolved user: {r.stderr}"
    assert "nothing is created" in r.stderr, f"the dry run must say it creates nothing: {r.stderr}"
    assert "svc.sh install web-prod" in r.stderr, (
        f"the plan must name the `svc.sh install` argument the real run would use: {r.stderr}"
    )
    assert not (tmp_path / "sudo.log").exists(), (
        "a dry run must not invoke sudo at all — it is a PLAN, and B1 says nothing is created"
    )


def test_a_runner_dir_the_sandbox_would_make_unreadable_is_refused(tmp_path: Path):
    """`ProtectHome=yes` + a `CI_RUNNER_BASE` under a home dir = a runner that starts and dies.

    `ReadWritePaths=` is the ONE sandbox value derived from a knob, and systemd DROPS a value it
    cannot parse rather than failing the unit — so both an unusable path and an unparsable one are
    refusals here, before anything is downloaded or registered.
    """
    env = _dropin_env(tmp_path, unit_present=False)

    for base in ("/home/someone/runner", "/root/runner", "/run/user/1000/runner"):
        r = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_BASE": base})
        assert r.returncode == 2, (
            f"{base} is hidden by ProtectHome=yes and must be a GUARD refusal (2), got "
            f"{r.returncode}: {r.stderr}"
        )
        assert "ProtectHome" in r.stderr, r.stderr

    for base in ("opt/runner", "a b/runner", "/opt/%i/runner"):
        r = _run("--count", "1", "--dry-run", env={**env, "CI_RUNNER_BASE": base})
        assert r.returncode == 1, (
            f"{base!r} is not a path systemd can carry in ReadWritePaths= and must be a usage "
            f"error (1), got {r.returncode}: {r.stderr}"
        )
    assert not (tmp_path / "sudo.log").exists(), "a refused plan must mutate nothing"


def test_an_existing_units_identity_is_reported_and_never_retro_fitted(tmp_path: Path):
    """⛔ A REPAIR RUN MUST NOT RE-POINT OR RESTART A SERVING UNIT (#15267 B1).

    `tools/runner_autoscale.py` calls this installer on a SCHEDULE, so an install-time restart of a
    unit whose `User=` differs would kill whatever job that runner is serving — a queue outage
    caused by the repair path. The migration is therefore REPORTED (with the exact commands) and
    left to the runbook's staged rollout, which performs it box by box while the box is idle.
    """
    env = _dropin_env(tmp_path, unit_present=True)
    _svc_stub(Path(env["CI_RUNNER_BASE"]), Path(env["CI_RUNNER_UNIT_DIR"]), _unit_for(), log=tmp_path / "sudo.log")
    # the unit already serves as the OLD identity — this is the state every fleet box is in
    bin_dir = Path(env["PATH"].split(":")[0])
    _stub_tool(
        bin_dir,
        "systemctl",
        f'printf "%s\\n" "$*" >> {tmp_path / "systemctl.log"}\n'
        'case "$*" in *"-p User"*) printf "the-old-login-user\\n" ;; esac\n'
        "exit 0",
    )

    r = _run("--count", "1", "--fallback", "off", env=env)
    assert r.returncode == 0, f"install must succeed, got {r.returncode}: {r.stderr}"
    assert "the-old-login-user" in r.stderr and "svc.sh uninstall" in r.stderr, (
        f"the mismatch must be REPORTED with the migration commands, not silently accepted: {r.stderr}"
    )
    # ⛔ AND THE `_work` MODE IS ONE OF THE THINGS THAT IS *REPORTED*, because the runbook sells it as
    # the isolation property (0700: writable by the service user and nobody else) and tells the
    # operator that a scheduled pass will TELL them it was left alone rather than migrate it. The
    # mode is skipped on this branch (`chmod` is in the matched-only arm above), so if the warning
    # stops naming it the operator is told nothing and has no reason to check — which is exactly how
    # a box keeps an `_work` at 0755 while the runbook says every pooled box is at 0700. Measured:
    # deleting the clause from the installer's WARNING left this whole suite green before this arm.
    assert "_work" in r.stderr and "0700" in r.stderr, (
        "the mismatch warning must name the `_work` mode it did NOT tighten — the runbook tells the "
        f"operator this pass reports it: {r.stderr}"
    )

    log = (tmp_path / "sudo.log").read_text()
    for forbidden in ("svc.sh install", "svc.sh uninstall", "svc.sh stop", "systemctl restart", "chown"):
        assert forbidden not in log, (
            f"a repair run must not {forbidden!r} an existing unit — that kills a serving job:\n{log}"
        )
    # ⛔ `chown` IS IN THAT LIST FOR A SEPARATE, MEASURED REASON: reassigning the tree to
    # `ci-runner` while the unit still runs as the old user takes it away from the account that
    # is actually serving. Its jobs could no longer write `_work`/`_diag`, and the next (re)start
    # would run `ExecStartPre` as the old user against a `ci-runner`-owned tree and fail to start.
    # The scheduled fill path (`runner_autoscale.py`) invokes this installer WITHOUT `--user`, so
    # an unconditional chown is an outage on a timer. Ownership moves as its own migration step
    # (the WARNING above and the runbook's staged rollout).
    assert "ci-runner:ci-runner" in r.stderr, (
        "the reported migration must name the ownership transfer the operator has to perform — "
        f"the installer deliberately does not do it on a scheduled pass: {r.stderr}"
    )


def test_the_base_guards_gate_the_install_and_not_the_read_only_modes(tmp_path: Path):
    """⛔ THE `CI_RUNNER_BASE` GUARDS ARE FOR THE DROP-IN, SO ONLY AN INSTALL PAYS THEM.

    `ReadWritePaths=<BASE>` is written by the install path alone; the guards exist because systemd
    DROPS an unparseable path. Evaluated unconditionally they became a FALSE BLOCK: a box already
    installed under a home dir (or with a relative base) could no longer be INSPECTED
    (`--status`), RE-LABELLED (`--repair-labels`, which only talks to `gh`) or UNINSTALLED — and
    uninstall is the cleanup path for exactly such a box. The runbook states the same rule for the
    arch guard. Pinned both ways: the install still REFUSES (the guard is not weakened), and the
    read-only modes proceed.
    """
    base_env = _dropin_env(tmp_path, unit_present=True)
    _svc_stub(Path(base_env["CI_RUNNER_BASE"]), Path(base_env["CI_RUNNER_UNIT_DIR"]), _unit_for(), log=tmp_path / "sudo.log")
    # the stub lives in the real temp base; only the RESOLVED base the guards read is a home path
    env = dict(base_env, CI_RUNNER_BASE="/home/someone/gh-runner-x64")

    # the guard is NOT weakened: an install under a home dir is still refused, exit 2, nothing attempted
    install = _run("--count", "1", "--dry-run", env=env)
    assert install.returncode == 2, (
        f"an install under a home dir must still be REFUSED by the guard, got {install.returncode}: "
        f"{install.stderr}"
    )
    assert "under a home directory" in install.stderr, install.stderr

    # …and the modes that never write a unit are not blocked BY THIS GUARD. (`--repair-labels` can
    # still refuse for its own reason — an unreadable pool state — so the assertion is on the
    # guard's own message, not on the exit code.)
    for mode in ("--status", "--repair-labels", "--uninstall"):
        r = _run(mode, env=env)
        assert "under a home directory" not in r.stderr, (
            f"{mode} performs no install, so the BASE guard must not refuse it — a box installed "
            f"under a home dir still has to be inspectable, relabellable and removable: {r.stderr}"
        )
