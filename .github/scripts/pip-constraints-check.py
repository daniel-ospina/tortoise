#!/usr/bin/env python3
"""Drift gate for `.github/pip-constraints.txt` (#15284).

WHY THIS EXISTS
    The file pins the CI pip prefix to the lock for the packages whose FLOAT is
    measured to break the suite: pip's fresh resolution floated `fastapi` to
    0.165.1 against a floated `opentelemetry-api` 1.46.0, whose `get_logger`
    change turned every FastAPI-app test's setup into

        TypeError: get_logger() takes 1 positional argument but 3 positional
        arguments (and 1 keyword-only argument) were given

    ~10 legs red on diffs that touch no Python at all (#15284, #15286). Left
    alone, that file becomes a SECOND source of dependency truth — exactly what
    #494 forbids (pyproject.toml -> uv.lock -> requirements.txt). So it is a
    CONSUMER of the lock, and this gate fails closed the moment it stops
    agreeing with it.

WHAT IT CHECKS, AND WHY EACH ONE IS LOAD-BEARING
    1. every pin in the constraint file is a `name==version` EXACT pin. A range
       re-introduces the drift the file exists to stop, silently: a floated
       `fastapi` release can raise its `opentelemetry-api` floor above ours and
       pip then fails to resolve at all, in every job at once.
    2. every pin equals `requirements.txt`'s pin for that package — the exported
       artifact the deployed image installs. A mismatch means the pip prefix
       would test a different version than we ship.
    3. every pin equals `uv.lock`'s pin. `requirements.txt` is derived from the
       lock; checking the lock itself is what catches a hand-edited export.
    4. EVERY DECLARED workflow still EXPORTS the file as `PIP_CONSTRAINT`, at
       WORKFLOW scope, with the ONE accepted value, and no other scope may
       override it — including a `run:` body writing `$GITHUB_ENV` or unsetting
       it inline, which shadows the workflow value for the rest of the job with
       every YAML scope clean. Without these, the constraint file is dead weight
       and every check above passes while the defect is back — a gate that cannot
       fail is worse than no gate, because it reads as coverage.

FAIL-CLOSED, ALWAYS
    A missing/unreadable file, an unparseable line, a duplicate pin, a package
    absent from the lock or from `requirements.txt`, or a workflow that stopped
    exporting the file: each is a non-zero exit naming the fix. There is no
    "nothing to compare, so pass" path.

USAGE
    python3 .github/scripts/pip-constraints-check.py [--repo-root DIR]
    exit 0 = the constraint file agrees with the lock and every declared workflow
    exports it; exit 1 = a named divergence (the message says what to change).
"""

from __future__ import annotations

import argparse
import posixpath
import re
import sys
from pathlib import Path

try:
    import yaml
    # Only `manifest-integrity` runs this (it installs pyyaml for its other gates), but a
    # MISSING parser must be a loud failure, never a skipped check: the export arm is the
    # half that keeps the pins from applying to nothing (#15284).
except ImportError as _yaml_absent:  # pragma: no cover - exercised by the declared absence, not a test
    print("::error::pyyaml is not importable, so the workflows' `env:` export cannot be measured — refusing to pass it unrun (#15284)", file=sys.stderr)
    raise SystemExit(1) from _yaml_absent

CONSTRAINTS = Path(".github/pip-constraints.txt")
REQUIREMENTS = Path("requirements.txt")
LOCK = Path("uv.lock")
# Workflows whose jobs install the project into a pip prefix and then run tests against
# that prefix. NOT "every workflow that installs": a workflow belongs here when a
# floated pip resolution can RED A PR through it. The rest of `.github/workflows/`
# either does not install the project into a prefix the suite runs from, or triggers
# only on `schedule` / `workflow_dispatch` / `push` to main, so it cannot red a PR on
# this repo's required gate. That exclusion was read off each workflow's `on:` block
# by hand and is NOT mechanically enforced — `tests/test_pip_constraints_gate.py::
# test_the_declared_population_is_the_real_population` enforces the half that matters
# in practice: anything that DOES export this file must be declared here, so no
# exporter can silently stop and leave the pins applying to a subset. A workflow added
# here must ALSO export the file; the export arm below is what keeps that honest.
EXPORTING_WORKFLOWS = (
    Path(".github/workflows/python-ci.yml"),
    Path(".github/workflows/ci.yml"),
    Path(".github/workflows/post-merge-validation.yml"),
)

EXACT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;#]+)$")
REQ_LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")
LOCK_NAME = re.compile(r'^name = "([^"]+)"$')
LOCK_VERSION = re.compile(r'^version = "([^"]+)"$')


def normalise(name: str) -> str:
    """PEP 503 normalisation, so `OpenTelemetry_API` and `opentelemetry-api` agree."""
    return re.sub(r"[-_.]+", "-", name).lower()


#: The ONLY accepted spelling for the exported value — ONE, because a second accepted spelling is a
#: second truth: `tests/test_capstone_preregistration_9075.py::_SAFE_ENV_VALUES` pins the same value
#: for the same variable (it guards the workflow-`env:` allow-list), and while this gate blessed the
#: bare relative path the capstone refused it — a maintainer taking this gate's own documented
#: alternative got a green gate and a red REQUIRED shard (#15284 review round 3). The expression
#: resolves to the checkout root, which is also the step's working directory, so nothing is lost.
_EXPORT_PREFIXES = ("${{ github.workspace }}/",)


def _accepted_value(value: object) -> bool:
    """True only for an EXACT accepted spelling — never a substring match (#15284 review)."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    return any(text == prefix + CONSTRAINTS.as_posix() for prefix in _EXPORT_PREFIXES)


#: Composite actions whose `run:` bodies MAY write `PIP_CONSTRAINT`. Exactly one, and the reason is
#: structural: `install-cpu-torch` merges the inherited file instead of replacing it, and
#: `tests/test_install_cpu_torch_constraint_15284.py` runs that block. Any OTHER local action that
#: writes the variable is a shadow, and is refused.
_MERGING_ACTIONS = frozenset({".github/actions/install-cpu-torch"})

#: The exact extent of `install-cpu-torch`'s merge, the ONLY block in the tree allowed to write
#: `PIP_CONSTRAINT`. Shared with `tests/test_install_cpu_torch_constraint_15284.py`, and ⛔ the two
#: copies are HELD EQUAL BY A TEST (`test_the_merge_block_sentinels_are_the_SAME_in_the_gate_and_the_suite`)
#: because they used to be independent: round 28 closed a fail-open that was exactly a DIVERGENCE
#: between this file's cut and the suite's cut (this one removed through the newline AFTER the end
#: sentinel, the suite stops at its START, and a shadow on that line was invisible to both). A
#: comment saying "verbatim" is what let that happen, so the claim is now an assertion.
#: which RUNS that slice.
_MERGE_BLOCK_START = "constraint=\"${RUNNER_TEMP:-/tmp}/torch-cpu-constraint.txt\""
_MERGE_BLOCK_END = 'echo "Pinned torch=='



def _logical_code_lines(body: str) -> list[tuple[int, str]]:
    """Shell LOGICAL lines with their FIRST PHYSICAL line number, comments dropped, continuations joined.

    ⛔ A PHYSICAL-LINE SCAN IS A FALSE PASS (#15284 review round 4, P1). Every `run: |` block in
    these workflows wraps with a trailing backslash, so `python -m pip install -e ".[test]" \\` +
    `--isolated` puts the flag and the command on different physical lines — measured rc=0 for the
    continuation form while the one-liner reddened.

    ⛔ AND THE ORDER IS LOAD-BEARING (#15284 review round 5, P2): joining FIRST merges a comment
    ending in a backslash with the command below it, and the resulting line then starts with `#` and
    is discarded — measured rc=0 over
    `# fetch deps \\` + `pip install --isolated -e .`, which bash EXECUTES (a trailing backslash on a
    comment does not continue the comment). So comments are dropped before the join.

    ⛔ THIS IS THE ONLY COMMENT SCANNER (#15284, round-31 review P3): a second, per-physical-line copy
    named `_strip_trailing_comment` sat beside it with NO callers while its docstring claimed
    "single-line callers" that did not exist — two copies of the shell scanner is the exact shape
    round 28 found between this file and the block suite, and it would have had to be fixed twice.
    It is deleted, not reconciled: one scanner, no drift.

    ⛔ THE QUOTE/ESCAPE STATE IS CARRIED ACROSS THE WHOLE BODY, AND THE LINE NUMBER IS THE PHYSICAL ONE
    (#15284, round-30 review P2 + P3 — both measured):

      * A per-LINE strip resets `quote` at every newline, but bash does NOT: an unterminated `"` at
        the end of one line keeps the quoting open, so a `#` at the start of the next line is DATA
        and the command after the closing quote runs. Measured rc=0 over a `run:` body of
        `NOTE="see the warning:` / `# do not pass --isolated" ; pip install --isolated -e .` — the
        gate printed OK while `bash` executed the install (and the same bytes on ONE line red).
      * The reported number used to be the index in the JOINED text, so a body with four comment
        lines above a shadow reported `(line 3: …)` for a shadow on physical line 6 — the only
        actionable thing a reader gets from the red, pointing at the wrong place in a `run:` block
        that is hundreds of lines long.

    So this is ONE scanner over the body: it tracks quote kind, escape and word-start exactly as
    a comment scanner does, and it keeps the physical line number of the line each logical line
    STARTS on.
    """
    logical: list[tuple[int, str]] = []
    current: list[str] = []
    start_line = 1
    quote: str | None = None
    escaped = False
    at_word_start = True
    continued = False  # previous physical line ended in an unescaped backslash

    def flush() -> None:
        nonlocal current, continued
        text = "".join(current)
        if text.strip():
            logical.append((start_line, text.strip()))
        current = []
        continued = False

    for line_no, raw in enumerate(body.splitlines(), 1):
        if not current:
            start_line = line_no
        # ⛔ A NEWLINE IS WHITESPACE, SO IT STARTS A WORD — but not inside a quote, and not when the
        # previous line ended in a backslash (`continued`) that joined them into one word. Without
        # this reset, a full-line comment left `at_word_start` False and the NEXT line's leading `#`
        # was read as data (measured: the committed tree redded on every comment that names the
        # variable, which is the false-block twin of the fail-open this scanner removes).
        if quote is None and not continued:
            at_word_start = True
        for index, char in enumerate(raw):
            if escaped:
                escaped = False
                at_word_start = False
                current.append(char)
                continue
            if quote is not None:
                current.append(char)
                if quote in ('"', "ansi") and char == "\\":
                    escaped = True
                elif char == quote or (quote == "ansi" and char == "'"):
                    quote = None
                continue
            if char == "\\":
                # A trailing backslash CONTINUES the logical line; anywhere else it escapes the next
                # character, which is why `done\ #` keeps its `#` as data (round 29).
                escaped = True
                at_word_start = False
                if index == len(raw) - 1:
                    continued = True
                    current.append(" ")
                else:
                    current.append(char)
                continue
            if char == "'" and current and current[-1] == "$":
                # ⛔ `$'…'` IS ANSI-C QUOTING, AND BASH HONOURS `\'` INSIDE IT (#15284, round-31
                # review P1 — measured). Treating it as a plain single quote meant `\'` CLOSED the
                # quote, so `echo $'it\'s # ' ; PIP_CONSTRAINT=/tmp/e pip install -e .` had its `#`
                # read as a comment opener and THE REST OF THE LINE deleted from every arm — gate
                # rc 0 (OK) while bash ran the install. Same class as round 29's `\ #`, wider radius.
                quote = "ansi"
                at_word_start = False
                current.append(char)
                continue
            if char in "\"'":
                quote = char
                at_word_start = False
                current.append(char)
                continue
            if char == "#" and at_word_start:
                break  # rest of THIS physical line is a comment; the quote state persists
            current.append(char)
            at_word_start = char.isspace()
        if not continued:
            flush()
        escaped = False  # a backslash cannot escape a newline boundary it did not join
    flush()
    return logical


#: A PROVABLE READ of the variable: `$PIP_CONSTRAINT`, `${PIP_CONSTRAINT}`, `"${PIP_CONSTRAINT:?msg}"`,
#: and `${PIP_CONSTRAINT:-}`. This is a NAME-level test — it does not judge whether the default is a
#: file pip would read, which is why a non-empty `:-` default still has to pass
#: `_accepted_uv_constraint` when it is used AS a `--constraint` argument.
_READ_RE = re.compile(r"\$\{?PIP_CONSTRAINT\b[^}\s]*\}?")

#: Quoted spans. Used ONLY to decide whether a line is a PURE output statement: `;`/`&&`/`(` inside
#: an `echo` argument are characters, not control flow. ⛔ Never used to blank a line before a SHADOW
#: test — quoted text is executable through `export`/`env`/`bash -c`/`eval`/`sudo` (round 6, P1).
#: BOTH quote kinds, used ONLY for the control-operator test inside `_is_prose`: a `;` inside
#: `echo "a; b"` is a character, not control flow. ⛔ It is NEVER used to blank a line before a SHADOW
#: test — quoted text is executable through `export`/`env`/`bash -c`/`eval`/`sudo` (round 6) and
#: through `$(…)`/backticks inside double quotes (round 7), which is why the substitution test reads
#: the RAW line.
_QUOTED_RE = re.compile(r'"[^"]*"|\'[^\']*\'')

#: A SHELL PROGRAM IN AN ARGUMENT — `bash -c '…'`, `sh -c "…"`, `eval "…"`, `sudo … sh -c '…'`.
#: The program is CODE, so it is analysed by recursion rather than by pattern. ⛔ THIS IS THE ROUND-6
#: FALSE PASS: `bash -c 'PIP_CONSTRAINT=/dev/null python -m pip install -e .'` SET the variable and a
#: blanket quote-blank read it as prose (measured rc=0). The round-7 follow-up found the same defect
#: one level down — a `$(…)` or a backtick inside DOUBLE quotes is executable too, and the operator
#: test was being run on a line those had already been stripped from.
#: ⛔ `c` NEED NOT BE THE LAST LETTER OF THE CLUSTER (#15284 review round 14): `bash -ce '<program>'`
#: is ordinary bash (`-c` with `-e`) and `-[a-z]*c` missed it, so once the uv anchor stopped reading
#: quoted text the program was analysed by NOTHING — green over an unconstrained install.
_PROGRAM_IN_QUOTES_RE = re.compile(
    r"\b(?P<shell>bash|sh|zsh|dash|ksh)\s+"
    # ⛔ AN OPTION MAY CARRY AN ARGUMENT, OR BE SPELLED WITH TWO DASHES (#15284 review round 21).
    # The grammar used to be `(?:-[a-zA-Z]+\s+)*-[a-zA-Z]*c[a-zA-Z]*`, which cannot skip `-o pipefail`,
    # `-init-file /dev/null` or `--posix` — so the regex did not match the wrapper AT ALL, and since the
    # uv arm blanks quoted text (round 13), nothing else read the program: `bash -o pipefail -c '<install>'`
    # printed OK over a running install. A `shell: bash` step runs exactly this spelling
    # (`bash --noprofile --norc -eo pipefail {0}`); only a step with NO `shell:` key gets `bash -e {0}`.
    # ⛔ THE ARGUMENT MAY BE QUOTED (#15284 review round 22): `bash -o "pipefail" -c '<install>'` is the
    # same argv as the unquoted spelling (the shell strips the quotes before bash sees it), but
    # `[^\s'\"]+` could not span `"pipefail"`, so the wrapper regex did not match and — the uv arm
    # blanks quoted text — NOTHING read the program: OK over an install that really ran.
    # ⛔ ONE TOKEN PER ITERATION, OR THE PATTERN IS EXPONENTIAL (#15284, round-32 review P1 —
    # measured). The previous form allowed `(?:ARG)?` per option, so every token could be read EITHER
    # as an option OR as the argument of the one before it — 2^n parses. A `run:` line of
    # `bash -a -a … -a` (101 chars, no `-c` to match) took **1.43 s**, and at 137 chars it exceeded a
    # 90 s timeout: `manifest-integrity` declares `timeout-minutes: 5`, so a hostile body killed the
    # REQUIRED leg with no divergence named — the exact failure this arm's own comment says it fixed
    # for the uv pattern. Each iteration here consumes exactly ONE token (an option, a bare word, or
    # a quoted string), so the run is linear in the line's length and the `-c` decision is left to
    # the single required token after it.
    # NB the iteration carries its TRAILING whitespace, not a leading one: the `\s+` after the shell
    # name has already consumed the first space, so a leading `\s+` in the iteration made the group
    # require a second one and the wrapper stopped matching at all (measured: `bash -c '…'` → None).
    r"(?P<opts>(?:(?:--?[a-zA-Z][a-zA-Z-]*|[^\s'\"]+|'[^']*'|\"[^\"]*\")\s+)*"
    r"--?[a-zA-Z]*c[a-zA-Z]*)\s+"
    r"(?P<q>['\"])(?P<program>.*?)(?P=q)"
    r"|\beval\s+(?P<q2>['\"])(?P<program2>.*?)(?P=q2)"
)

#: ⛔ A NOEXEC WRAPPER EXECUTES NOTHING (#15284 review rounds 15, 16): `bash -n -c '<program>'` reads
#: the script and does not run it, so recursing into its program reds a command that cannot shadow the
#: constraint. `-n` inside a cluster counts (`-nc`, `-cn`, `-exn`).
#: ⛔ TEST THE TOKEN, NOT A SUBSTRING (#15284 review round 16): bash resolves `-norc`, `-noprofile` and
#: `-noediting` to its LONG options, and none of them sets noexec — measured, `bash -norc -c 'echo
#: "flags=$-"'` prints `flags=hBc`, i.e. the program RAN. A substring test read the `n` of `noc` as
#: `-n` and blessed an executing install. There is no `--noexec` in bash at all (`bash: --noexec:
#: invalid option`, rc=2), so it is not modelled here either.
#: ⛔ THE PREDICATE ANSWERS "CAN THIS PROGRAM RUN", NOT "DOES IT SET `-n`" (#15284 review round 17).
#: A wrapper whose option cluster the SHELL REJECTS never runs its program, so recursing into it would
#: red a command that cannot shadow the constraint — and the arm's own message would assert that it
#: ran. Measured on this box: `bash -nop -c 'echo RAN'` and `bash -nI -c 'echo RAN'` exit 2 with
#: "invalid option name" and print nothing; `sh -norc -c …` exits 2 with "Illegal option"; while
#: `sh -nI -c 'echo RAN'` (dash's own `-I`) is accepted and prints nothing because it IS noexec.
#: So: a valid short cluster for THAT shell counts (`-n` inside it means noexec); bash's exact
#: one-dash long options `-norc`/`-noprofile`/`-noediting` also RUN; everything else cannot run.
#: ⛔ MEASURED, NOT TYPED FROM MEMORY (#15284 review rounds 18, 19). The predicate asks "can this
#: wrapper run", so the set is each shell's ACCEPTED option letters — nothing more. Measured on this box
#: (bash 5.2.21, dash 0.5.12, `/usr/bin/sh` → dash) by running `<shell> -<letter> -c 'echo RAN'` for
#: every ASCII letter: accepted-and-ran and accepted-and-silent (`-n`, and `-D`, which implies `-n`)
#: both count as accepted. Two consecutive rounds were lost to hand-typed alphabets — round 18 omitted `c`, which
#: silently disarmed the arm for four shells; round 19 omitted dash's `m p E V, which left
#: `sh -m -c '<install>'` GREEN, and over-included bash's `d o`, which redded invocations bash rejects.
_SHELL_ACCEPTED_FLAGS = {
    "bash": frozenset("abcefhiklmprstuvxBCEHPTnD"),
    "sh": frozenset("abcefilmpsuvxCEIVn"),
    "dash": frozenset("abcefilmpsuvxCEIVn"),
}
#: The shells `_PROGRAM_IN_QUOTES_RE` names. zsh and ksh are NOT measured here (neither is installed on
#: this box), so they are deliberately NOT in the table above: an unmeasured shell falls through to
#: "assume it runs", which is the fail-closed direction — a false red is recoverable, a green over an
#: unconstrained install is the #15284 defect itself.
_WRAPPER_SHELLS = ("bash", "sh", "zsh", "dash", "ksh")

#: ⛔ BASH'S ONE-DASH LONG OPTIONS ARE A CLASS, NOT THREE SPELLINGS (#15284 review round 20).
#: `bash -<opt> -c '<cmd>'` runs the command for ANY of bash's long option names, and exact whole
#: words only (`-posi`, `-verb`, `-nopr` all exit 2). Teaching `-norc`/`-noprofile`/`-noediting` alone
#: left `bash -posix -c '<install>'`, `-restricted` and `-verbose` GREEN over an install, because a
#: failed short-cluster test is NOT proof that the shell rejected the token — it only proves the token
#: is not a cluster. Measured on this box by creating a marker file from each spelling.
_BASH_LONG_OPTIONS_RUN = frozenset(
    {
        "debug",
        "debugger",
        "init-file",
        "login",
        "noediting",
        "noprofile",
        "norc",
        "posix",
        "pretty-print",
        "rcfile",
        "restricted",
        "verbose",
    }
)
#: The bash long options that print and/or exit, so nothing after them runs.
_BASH_LONG_OPTIONS_SILENT = frozenset({"dump-po-strings", "dump-strings", "help", "version"})

#: ⛔ SOME SHORT OPTIONS TAKE AN ARGUMENT (#15284 review round 21): `bash -o pipefail -c '<cmd>'` and
#: `bash -euo pipefail -c '<cmd>'` RUN the command, and `-eo pipefail` IS a runner spelling: a step
#: declaring `shell: bash` runs `bash --noprofile --norc -eo pipefail {0}` (`ai-review-gate.yml:913-914`,
#: `post-merge-validation.yml:461-462`); only a step with NO `shell:` key gets `bash -e {0}`
#: (`deploy-pages.yml:900-903`). `o` and `O` are
#: the argument-taking ones, and WITHOUT a following argument bash rejects them outright
#: (`bash -o -c 'echo RAN'` → `-c: invalid option name`), so the grammar's captured argument decides.
_ARGUMENT_TAKING_SHORT = {
    # bash's `-o name` and `-O shopt`; dash/sh have no argument-taking short option in this form.
    "bash": frozenset({"o", "O"}),
    "sh": frozenset(),
    "dash": frozenset(),
    # zsh and ksh take `-o option` too. Their ALPHABETS are unmeasured here, but this one fact is not
    # an inference: without it their argument reads as a script word and the wrapper goes GREEN over a
    # running install (#15284 review round 23) — the fail-open direction.
    "zsh": frozenset({"o"}),
    "ksh": frozenset({"o"}),
}
#: The bash one-dash long options that CONSUME the next word (`-init-file f`, `-rcfile f`).
_BASH_LONG_OPTIONS_WITH_ARGUMENT = frozenset({"init-file", "rcfile"})

#: ⛔ `-D` IMPLIES `-n` (#15284 review round 20): `bash -D -c 'echo "$HOME"'` prints nothing and
#: creates no marker, so a wrapper carrying it cannot shadow the constraint either.
_NOEXEC_LETTERS = {
    "bash": frozenset("nD"),
    "sh": frozenset("n"),
    "dash": frozenset("n"),
}


def _wrapper_cannot_run(shell: str, opts: str) -> bool:
    """True when nothing runs: the shell rejects the cluster, the cluster sets noexec, or the wrapper
    hands the rest of the line to a SCRIPT instead of executing it as commands."""
    accepted = _SHELL_ACCEPTED_FLAGS.get(shell)
    noexec_letters = _NOEXEC_LETTERS.get(shell, frozenset("n"))
    arg_short = _ARGUMENT_TAKING_SHORT.get(shell, frozenset())
    opts = opts.replace("'", "").replace('"', "")  # quoting is a shell detail, not part of the flag
    tokens = opts.split()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token.startswith("-"):
            # ⛔ A BARE WORD IS THE SCRIPT bash runs (#15284 review round 22): `bash -norc /dev/null -c
            # '<install>'` executes nothing — bash reads /dev/null as the program — while the grammar
            # had swallowed `/dev/null` as if it were `-norc`'s argument.
            # ⛔ BUT ONLY WHERE THE ALPHABET IS KNOWN (#15284 review round 23): for an unmeasured shell
            # this word may be an OPTION ARGUMENT, and reading it as a script disarmed the fall-through
            # — `zsh -o pipefail -c '<install>'` runs, and it went green.
            if accepted is not None:
                return True
            continue
        letters = token.lstrip("-")
        consumes_argument = False
        if shell == "bash":
            if letters in _BASH_LONG_OPTIONS_SILENT:
                return True
            if letters in _BASH_LONG_OPTIONS_RUN:
                consumes_argument = letters in _BASH_LONG_OPTIONS_WITH_ARGUMENT
                if consumes_argument:
                    if index >= len(tokens) or tokens[index].startswith("-"):
                        return True  # `-init-file -c …` — bash rejects it
                    index += 1
                continue
        # ⛔ THE TRAILING LETTER OF A CLUSTER MAY CONSUME THE NEXT WORD (#15284 review round 21), and
        # the REST of the cluster still decides noexec (#15284 review round 22): `-no pipefail` and
        # `-nO extglob` run NOTHING, while `-euo pipefail` runs.
        # ⛔ THE ARGUMENT-TAKING LETTER NEED NOT BE TRAILING (#15284 review round 23): `bash -ox
        # pipefail` applies BOTH `-o pipefail` and `-x` and RUNS the program, while the round-22 model
        # only looked at `letters[-1]` and then read the cluster as rejected — green over an install.
        if set(letters) & arg_short:
            letters = "".join(letter for letter in letters if letter not in arg_short)
            if index >= len(tokens) or tokens[index].startswith("-"):
                # `-o -c …`: for a MEASURED shell that is a rejection (`bash: -c: invalid option
                # name`) and nothing runs. For an unmeasured one it is not proof of anything, so it
                # falls through to "assume it runs" — the fail-closed direction (#15284 round 23).
                if accepted is not None:
                    return True
                continue
            index += 1
        if accepted is None:
            # An UNMEASURED shell (zsh, ksh): assume the token runs unless it is an UNMIXED noexec
            # cluster, which is the fail-closed direction — a false red is recoverable, a green is the
            # #15284 defect.
            # ⛔ `letters and` MATTERS ONCE zsh/ksh JOIN THE ARGUMENT-TAKING TABLE (#15284 review
            # round 24): removing `o` from `-o` leaves an EMPTY cluster, and an empty set is a subset
            # of every noexec set, so the wrapper would be blessed. (The green round 23 shipped for
            # `zsh -o pipefail` came from the SCRIPT-WORD rule above, not from this line.)
            if letters and set(letters) <= noexec_letters:
                return True
            continue
        if set(letters) <= accepted:
            if set(letters) & noexec_letters:
                return True  # noexec
            continue
        return True  # the shell rejects the token and exits before running anything
    return False


#: An ASSIGNMENT of the variable, in ANY quoting, at a command position — including the rescoping
#: builtins (`export`/`declare -x`/`readonly`/`local`/`typeset`) and the `env "X=…"` form.
_ASSIGN_RE = re.compile(
    r"(^|[;&|(]\s*)((export|declare|readonly|local|typeset|env|sudo)\s+(-\w+\s+)*)*PIP_CONSTRAINT="
)

#: The QUOTED form needs a BUILTIN in front of it. ⛔ `["']?` after "command position" matched the
#: opening quote of an `echo` ARGUMENT, so `sudo make install && echo "PIP_CONSTRAINT=${PIP_CONSTRAINT}"`
#: was reported as an inline assignment (round 7 measured this false block on a line that only PRINTS
#: the value). A quote may open the assignment only after a rescoping builtin — `export "X=…"`,
#: `env "X=…" cmd` — which is exactly the shape round 6 found executable.
_QUOTED_ASSIGN_RE = re.compile(
    r"(^|[;&|(]\s*)((export|declare|readonly|local|typeset|env|sudo)\s+(-\w+\s+)*)+[\"']PIP_CONSTRAINT="
)

#: A SELF-ASSIGNMENT carries no shadow: `PIP_CONSTRAINT=$PIP_CONSTRAINT` (or its `${…}` form) sets the
#: variable to the value it already had. It appears inside informational strings
#: (`echo "… (PIP_CONSTRAINT=${PIP_CONSTRAINT:-unset})"`) and was the last false block the round-7
#: review measured — the read-strip removed the `${…}` half and left the `NAME=` prefix to trip the
#: catch-all.
_SELF_ASSIGN_RE = re.compile(r"PIP_CONSTRAINT=[\"']?\$\{?PIP_CONSTRAINT\b[^}\"'\s]*\}?")

_UNSET_RE = re.compile(r"\b(unset(\s+-\w+)*|env\s+-u)\s+[\"']?PIP_CONSTRAINT\b")

#: Stripping the WHOLE environment drops `PIP_CONSTRAINT` exactly as `env -u` does, without ever
#: naming it. ⛔ `sudo` RESETS the environment by default and does so in EVERY spelling (`sudo pip3`,
#: `sudo -H python3 -m pip`, `sudo -u root …`), so the match is bounded at command separators and
#: uses the same installer vocabulary as the other arms — the round-7 review measured `sudo pip3`
#: and `sudo -H python3 -m pip` GREEN, and a `sudo make install && echo "…"` line falsely RED.
#: The installer vocabulary, as ALTERNATIVES so one arm can widen without silently widening another.
#: ⛔ DUPLICATING IT IS WHAT LET ROUND 9'S FIX LEAK (#15284 review round 10): `_ENV_WIPE_RE` had
#: `(?:\s+-\S+)*` after `-m pip`, the corroborating regex did not, and `\b` could not rescue
#: `-mpip` (the `p` follows an `m`) — so the wipe matched, the AND did not, and
#: `sudo python3 -mpip -q install -e .` was GREEN for the combination.
_INSTALLER_ALTS = (
    r"(?<![\w.-])pip3?(?:\s+-\S+)*\s+(?:install|wheel|download)\b",
    r"python[0-9.]*\s*-m\s*pip(?:\s+-\S+)*\s+(?:install|wheel|download)\b",
    # ⛔ OPTIONS MAY SIT BEFORE `pip` OR BEFORE THE SUBCOMMAND (#15284, round-31 review P2 —
    # measured on uv 0.12.5: `uv --no-cache pip install` and `uv pip -q install` both install, and
    # both were GREEN because this arm required `uv pip <subcommand>` CONTIGUOUSLY; the catch-all
    # could not rescue them because the line names no `PIP_CONSTRAINT`).
    # ⛔ ONE TOKEN PER ITERATION, AND NO `=`-ONLY ASSUMPTION (#15284, round-32 review P2 — measured
    # twice). Two shapes were wrong here in turn:
    #   * `(?:--opt(?:=\S+)?|[A-Za-z_]\w*=\S+)*` — CodeQL reported three HIGH `py/redos` alerts:
    #     overlapping unlimited repetitions is the textbook catastrophic-backtracking form, and this
    #     gate runs on every PR.
    #   * the `{0,6}` repair — bounded the ambiguity instead of removing it, so it ALSO refused
    #     installs uv really runs: `uv --no-cache --verbose --no-progress --native-tls
    #     --color=never --cache-dir=/tmp/x pip install --target /tmp/t six` installs (uv 0.12.5) and
    #     was GREEN at seven options while RED at six. And it still missed the common
    #     space-separated globals: `uv --color never pip install …`, `uv --cache-dir /tmp/c pip …`.
    # So: every token between `uv` and `pip` is consumed ONE AT A TIME (option, option value, or
    # flag — the regex does not need to know which), with a generous bound for linearity, and `run`
    # is excluded because `uv run pip install` runs PIP itself, which DOES read `PIP_CONSTRAINT`.
    r"uv\b(?!\s+run\b)(?:\s+[^\s;|&]+){0,40}\s+pip\s+(?:-\S+\s+)*(?:install|sync|compile)\b",
)
_INSTALLER = "(?:" + "|".join(_INSTALLER_ALTS) + ")"

#: `uv pip <subcommand>` with uv/PIP options in EITHER position, named ONCE so the two arms that
#: need it cannot drift (the narrowing in rounds 12-13 was a fix applied to one copy).
_UV_PIP_INSTALL = _INSTALLER_ALTS[2]

#: The WIPE is what is being refused, so this arm keeps the bare-`uv pip` coverage it had before the
#: vocabulary was shared: `env -i uv pip list` installs nothing, but narrowing this branch is a
#: fail-closed arm losing coverage without saying so (#15284 review round 11).
_INSTALLER_OR_UV_PIP = "(?:" + "|".join((*_INSTALLER_ALTS, r"\buv\s+pip\b")) + ")"

_ENV_WIPE_RE = re.compile(
    r"\benv\s+(?:-i\b|--ignore-environment\b)"
    r"|\bsudo\b(?![^&|;]*\s(?:-E\b|--preserve-env\b))[^&|;]*" + _INSTALLER_OR_UV_PIP
)

_GITHUB_ENV_RE = re.compile(r">>?\s*\"?[^\"\s]*GITHUB_ENV|\btee\b[^|;]*GITHUB_ENV")

#: A line that can only PRINT: `echo`/`printf` (but not `printf -v`, which ASSIGNS), with no
#: operator and no command substitution. Double quotes are NOT protection — `"$(cmd)"` runs `cmd`.
_PROSE_HEAD_RE = re.compile(r"^(echo|printf)\b")
_PRINTF_ASSIGN_RE = re.compile(r"^printf\s+(-\w+\s+)*-v\b")
_OPERATOR_RE = re.compile(r">|[|]|&&|\|\||;|\$\(|`")


def _is_prose(code: str) -> bool:
    """True when the only thing this line can do is PRINT the value.

    ⛔ THE OPERATOR TEST MUST SEE THROUGH DOUBLE QUOTES (#15284 review rounds 6 and 7). Round 6
    blanked every quoted span, which made `export "X=…"` and `bash -c '…'` look like prose; round 7's
    fix still blanked DOUBLE-quoted spans before testing for `$(`/backtick — and inside double quotes
    a substitution IS executed (`echo "$(PIP_CONSTRAINT=/dev/null pip install -e .)"` was measured
    rc=0). So the substitution test runs on the RAW line, and only the control-operator test is
    quote-stripped (an `echo "a; b"` prints a semicolon).

    `printf -v NAME …` ASSIGNS its target, so it is code, not output.
    """
    if not _PROSE_HEAD_RE.match(code) or _PRINTF_ASSIGN_RE.match(code):
        return False
    if "$(" in code or "`" in code:
        return False
    # A write to `$GITHUB_ENV` is NOT prose — it sets the variable for the rest of the job — while a
    # redirect to anything else (`$GITHUB_STEP_SUMMARY`, a log) still cannot install anything:
    # `echo "never pass --isolated to pip" >> "$GITHUB_STEP_SUMMARY"` was refused by round 8's rule
    # as an `--isolated` install (#15284 review round 9).
    if _GITHUB_ENV_RE.search(code):
        return False
    target_stripped = re.sub(r">>?\s*[^\s|;&]+", "", _QUOTED_RE.sub("", code))
    return not _OPERATOR_RE.search(target_stripped)


def _shadow_reason(code: str, body: str = "") -> str | None:
    """Why this logical line shadows the constraint, or None when it only READS the variable.

    ⛔ A STATIC SHELL SCAN IS NOT A PROOF, SO IT MUST FAIL CLOSED (#15284 review rounds 5-7). Round 4
    enumerated six spellings and thereby NARROWED the arm — eight measured shadows went green. Round
    5 inverted it but blanked every quoted span, which made quoted-executable forms (`export "X=…"`,
    `bash -c '…'`) read as prose. Round 6 modelled wrappers but tested them as TEXT, so a line that
    merely PRINTED the value next to a `sudo` reddened (measured). The rules now:

      * a PROGRAM in an argument (`bash -c '…'`, `eval "…"`) is analysed by RECURSION, so the
        wrapper's own words cannot decide the verdict;
      * a PURE `echo`/`printf` (no operator, no `$(`, no backtick, not `printf -v`) is prose — the
        only place a bare `PIP_CONSTRAINT=` string is tolerated;
      * every other mention is refused UNLESS it is a provable READ;
      * three arms are not about the name: `pip --isolated`, `uv pip` that is not frozen and not
        constrained by the inherited file, and stripping the environment around an install.
    """
    # ⛔ BEFORE THE PROSE EARLY-RETURN (#15284 review round 9): the indirection spans TWO lines, so
    # the line that WRITES (`echo "PIP_CONSTRAINT=/d" >> "$ENV_FILE"`) is prose on its own — the
    # redirect names `$ENV_FILE`, not `$GITHUB_ENV` — and a prose-first order would let it through.
    # ⛔ THE INDIRECTION: the redirect and the assignment can sit on DIFFERENT lines
    # (`ENV_FILE="$GITHUB_ENV"` above, `echo "PIP_CONSTRAINT=…" >> "$ENV_FILE"` below). The scan runs
    # over CODE lines only — a body whose COMMENT quotes the hazard is not a shadow, and blaming a
    # provable read for what a comment said is un-fixable from the message (#15284 review round 7).
    code_body = "\n".join(line for _n, line in _logical_code_lines(body))
    if re.search(r"GITHUB_ENV", code_body) and any(
        # A REDIRECT is what distinguishes the write from the read: the printing line in the
        # PATH-export-plus-print case has no `>` and is prose (so it is not a shadow), while
        # `echo "PIP_CONSTRAINT=/d" >> "$ENV_FILE"` is prose-with-a-redirect and IS the write.
        "PIP_CONSTRAINT=" in line and (">" in line or not _is_prose(line))
        for _n, line in _logical_code_lines(body)
    ):
        return "writes `PIP_CONSTRAINT` to `$GITHUB_ENV` (through an indirection)"
    # SELF first: `PIP_CONSTRAINT=${PIP_CONSTRAINT}` is one token pair, and stripping the READ
    # half first would leave the `NAME=` prefix behind to trip the catch-all (measured).
    # ⛔ PROSE FIRST, UNCONDITIONALLY (#15284 review rounds 8 and 9). Round 8's guard was
    # `if "PIP_CONSTRAINT" not in code and _is_prose(code)`, so `echo "PIP_CONSTRAINT is set, never
    # pass --isolated to pip"` still reddened as an `--isolated` install. A line that can only PRINT
    # cannot install anything, and `_is_prose` refuses a `$GITHUB_ENV` write, so the ordering is safe.
    # ⛔ A PROCESS SUBSTITUTION IS A PROGRAM, NOT AN ARGUMENT (#15284, round-28 review P2 — measured).
    # `<(…)` and `>(…)` run their contents asynchronously, so `echo <(PIP_CONSTRAINT=/dev/null pip
    # install -e .)` PRINTS a filename while ALSO running an install with the variable blanked. The
    # prose early-return above judged the whole line by its `echo` head and cleared it, and the
    # operator list the earlier rounds built covers `$(…)` and backticks but not this third spelling
    # of the same feature. Measured on this tree before the arm existed: `echo <(pip --isolated
    # install)`, `echo <(PIP_CONSTRAINT=/dev/null pip install)` and `echo <(uv pip install)` all
    # returned None, i.e. a green gate over each; the identical text WITHOUT the `echo` head was
    # refused, which is what makes the head the defect rather than the construct.
    # ⛔ NOT FIXED BY ADDING `<(` TO THE OPERATOR LIST: that reds the committed tree at
    # `python-ci.yml:1597` (`done < <(printf … | python3 -c …)`, a legitimate redirect-from-substitution),
    # and it would still let the four shapes above through wherever the uv arm's redirect stripper
    # eats `(`+`uv` first (measured). The inner program is analysed by RECURSION, so the wrapper's
    # own words cannot decide the verdict — the same rule the `bash -c`/`eval` arm follows.
    for _sub in re.finditer(r"[<>]\((?:[^()]|\([^()]*\))*\)", code):
        _inner = _sub.group(0)[2:-1]
        _nested = _shadow_reason(_inner.strip(), _inner)
        if _nested is not None:
            return f"runs a PROCESS SUBSTITUTION whose program {_nested}"
    if _is_prose(code):
        return None
    if "--isolated" in code and re.search(r"(?:\bpip3?\b|\B-m\s*pip\b)", code):
        return "runs pip with `--isolated`, which ignores `PIP_CONSTRAINT`"
    if re.search(_UV_PIP_INSTALL, code):
        # ⛔ EVERY `--constraint`, not the first (#15284 review round 9): the flag is repeatable and uv
        # applies ALL of them, so `--constraint requirements.txt --constraint /tmp/evil.txt` was green
        # over a half-unvouched set — the threat the docstring names (a constraints file can carry
        # index options). A flag with NO argument is refused too.
        # ⛔ EVERY SPELLING (#15284 review rounds 10, 11, 12): `-cFILE` attached, extra spaces, a TAB,
        # and uv's own documented plural `--constraints`. All of them arrived one SIBLING at a time —
        # fixing the long form and leaving the short form on `[= ]` is exactly how the tab hole
        # survived its own round.
        constraint_re = re.compile(
            r"(?:--constraints?[=\s]\s*|-c[=\s]\s*|(?:^|\s)-c(?=\S))(\S*)"
        )
        # ⛔ A REDIRECTION IS NOT A COMMAND BOUNDARY (#15284 review round 12): it is legal BETWEEN
        # arguments, so splitting on `>` turned `… --constraint requirements.txt > /dev/null
        # --constraint /tmp/evil.txt` into two segments and the voucher from the first satisfied the
        # second. Strip redirections and their targets before segmenting.
        # ⛔ `>&file` (bash's stdout+stderr) and `>|file` (noclobber override) are redirection
        # OPERATORS too (#15284 review round 13): the target charset excluded `&`/`|`, so the
        # operator survived, `_OPERATOR_RE` split the invocation, and the tail was dropped — green
        # over an unvouched constraint, one sibling spelling the same way rounds 10 and 11 failed.
        unredirected = re.sub(
            r"\d*(?:>>?|<)[|&]?\s*&?\d+|\d*(?:>>?|<)[|&]?\s*[^\s;&|]+", " ", code
        )
        for segment in _OPERATOR_RE.split(unredirected):
            # ⛔ THE SAME ANCHOR *AND* THE SAME NARROWING AS THE OUTER TEST (#15284 review rounds
            # 12, 13): `(?<!\S)` refused a path-spelled `/usr/local/bin/uv` that `\b` accepts, and a
            # bare `\buv\s+pip\b` then demanded `--frozen`/`--constraint` from `uv pip list`,
            # `uv pip check`, an `|| echo "uv pip install failed"` and an echo quoting the command —
            # all read-only or pure text, all reds in the REQUIRED `manifest-integrity` job, with the
            # message blaming a resolved install that does not happen. Quoted text is blanked for the
            # anchor because that is prose, not a command; a wrapper's quoted program is still reached
            # by `_PROGRAM_IN_QUOTES_RE` below.
            if not re.search(_UV_PIP_INSTALL, _QUOTED_RE.sub("", segment)):
                continue
            # ⛔ EACH INVOCATION STANDS OR FALLS ON ITSELF (#15284 review round 12): `--frozen` in one
            # segment used to vouch the whole line, and constraints collected from one segment
            # vouched another — `uv pip install --constraint requirements.txt -e . && uv pip install
            # -e .` ran the second invocation unconstrained with the gate green.
            if re.search(r"--frozen\b", segment):
                continue
            constraints = list(constraint_re.finditer(segment))
            if not constraints:
                return (
                    "runs `uv pip` without `--frozen`/`--constraint` — uv reads `UV_CONSTRAINT`, "
                    "never `PIP_CONSTRAINT`, and resolves fresh from the index"
                )
            for constraint in constraints:
                argument = constraint.group(1).strip()
                if not argument or not _accepted_uv_constraint(argument):
                    return (
                        "runs `uv pip --constraint` naming a file this gate does not vouch for — the "
                        "resolved set is then unconstrained in practice"
                    )
    if _ENV_WIPE_RE.search(code) and re.search(_INSTALLER_OR_UV_PIP, code):
        return (
            "strips the environment (`env -i`/`--ignore-environment`, or `sudo` without `-E`) around "
            "an install — that drops `PIP_CONSTRAINT` without naming it"
        )
    # ⛔ EVERY WRAPPER, NOT THE FIRST (#15284 review round 14): `search()` returned the first quoted
    # program on the line, so `bash -c 'echo setup ok' && bash -c 'uv pip install -e .'` — and an
    # `eval "$(pyenv init -)"` before a shell wrapper — hid the install behind a harmless wrapper and
    # the gate printed OK. This arm is the ONLY reader of quoted text now that the uv anchor blanks
    # quotes, so a single-match read is a fail-open, not a short-cut.
    # ⛔ A QUOTED PROGRAM THAT IS ONLY BEING PRINTED IS PROSE (#15284 review round 15): iterating
    # every match also reached the `bash -c '…'` inside `echo "avoid: bash -c 'uv pip install -e .'"`
    # — the composition of two shapes this suite declares GREEN — because `_is_prose` is a
    # whole-line test with an `echo`/`printf` head. A match inside a pure-print segment is skipped;
    # the span test is used only to SKIP, never to select, so it cannot create a new miss.
    prose_spans: list[tuple[int, int]] = []
    _from = 0
    for _seg in _OPERATOR_RE.split(code):
        _i = code.find(_seg, _from)
        if _i == -1:
            continue
        _from = _i + len(_seg)
        if _seg.strip() and _is_prose(_seg.strip()):
            prose_spans.append((_i, _i + len(_seg)))
    for program in _PROGRAM_IN_QUOTES_RE.finditer(code):
        if any(start <= program.start() < end for start, end in prose_spans):
            continue
        # `opts`/`shell` are None for the `eval` alternative, which has no option cluster to inspect.
        if _wrapper_cannot_run(program.group("shell") or "bash", program.group("opts") or ""):
            continue
        inner = program.group("program") or program.group("program2") or ""
        nested = _shadow_reason(inner.strip(), inner)
        if nested is not None:
            return f"runs a WRAPPER whose program {nested}"
    if "PIP_CONSTRAINT" not in code:
        return None
    if _is_prose(code):
        return None
    if _GITHUB_ENV_RE.search(code):
        return "writes `PIP_CONSTRAINT` to `$GITHUB_ENV`"
    if _ASSIGN_RE.search(code) or _QUOTED_ASSIGN_RE.search(code):
        return "assigns `PIP_CONSTRAINT`"
    if _UNSET_RE.search(code):
        return "unsets `PIP_CONSTRAINT` for a command"
    if "PIP_CONSTRAINT" not in _READ_RE.sub("", _SELF_ASSIGN_RE.sub("", code)):
        return None
    return "mentions `PIP_CONSTRAINT` in a form this gate cannot prove is a read"


def _accepted_uv_constraint(argument: str) -> bool:
    """A `uv pip --constraint` argument this gate can vouch for.

    ⛔ FILE-SPECIFIC, NOT PREFIX-SPECIFIC (#15284 review round 9). Round 8 compared exact strings,
    which fixed the traversal and decoy forms but then REFUSED the real ones: the merged file is
    spelled `${RUNNER_TEMP:-/tmp}/torch-cpu-constraint.txt` in the very action that exports it, a
    step may spell the checkout root `$PWD` or `$GITHUB_WORKSPACE`, and `${PIP_CONSTRAINT:?must be
    set}` — the fail-loud form the variable arm's own docstring calls a provable read — was refused
    as a path. So the check normalises the KNOWN name forms to a canonical file and compares THOSE.
    Anything else is refused, including a relative path that escapes the checkout.
    """
    text = argument.strip().strip("\"'")
    # A read of the VARIABLE: the bare form, the EMPTY `:-` default, and the `:?` message form.
    # ⛔ `:-` WITH A NON-EMPTY DEFAULT WIDENS — it is not a read of the variable (#15284 review
    # rounds 10 and 11): it names a file pip reads when the variable is unset or empty, and
    # `${PIP_CONSTRAINT:-/tmp/evil.txt}` was accepted as one. Refused here as a constraint
    # argument, even though `_READ_RE` (a looser, name-level test) still matches it by name.
    if re.fullmatch(r"\$\{?PIP_CONSTRAINT(?::-(?=\})|:\?[^{}]*)?\}?", text):
        return True
    # shell spellings of the two vouched files, with the four prefixes this tree uses.
    # ⛔ NO ROOT-LEVEL `pip-constraints.txt` (#15284 review round 10): the committed file is
    # `.github/pip-constraints.txt`, and blessing the root-level name vouched for a file that does
    # not exist — a PR that ADDED one there made `uv pip install --constraint pip-constraints.txt`
    # green with an unvouched constraint file, which is this gate's whole threat model.
    variants = {
        ".github/pip-constraints.txt",
        "requirements.txt",
    }
    prefixed = re.fullmatch(
        r"\$(?:\{)?(?:GITHUB_WORKSPACE|PWD|GITHUB_WORKSPACE:\?[^{}]*|PWD:-\.)(?:\})?/(.+)", text
    )
    if prefixed is not None:
        # ⛔ normpath, never a CHARACTER strip: `lstrip("./")` eats the leading `.` of
        # `.github/...` and turned a vouched path into a refused one (round 8 fixed exactly this
        # class on the un-prefixed side; the prefixed branch reintroduced it).
        return posixpath.normpath(prefixed.group(1)) in variants
    if re.fullmatch(r"/tmp/torch-cpu-constraint\.txt", text):
        return True
    if re.fullmatch(r"\$\{?RUNNER_TEMP:-/tmp\}?/torch-cpu-constraint\.txt", text):
        return True
    if re.fullmatch(r"\$\{?RUNNER_TEMP\}?/torch-cpu-constraint\.txt", text):
        return True
    if "$" in text or text.startswith(("/", "~")):
        return False
    if ".." in text.split("/"):
        return False
    return posixpath.normpath(text) in variants


def _inline_with_scripts(step: dict) -> list[str]:
    """Every STRING value under a step's `with:`, which is code the workflow file carries inline.

    ⛔ A REMOTE ACTION'S BODY IS UNREAD, BUT ITS `with: SCRIPT` IS IN THIS FILE (#15284, round-27
    review P3 — measured rc 0). The refusal design above skips a `uses:` that is not a local path
    because "a pinned remote action this gate cannot read" — true of the action's own code, and
    FALSE of an inline `with: script:`. `actions/github-script@v7` with
    `script: require('fs').appendFileSync(process.env.GITHUB_ENV, 'PIP_CONSTRAINT=/tmp/evil.txt')`
    writes the variable from text this gate has already parsed, and exited 0. `with:` is scanned
    for the same reason `run:` is: it is code, and it is in the tree.
    """
    scripts: list[str] = []
    for value in (step.get("with") or {}).values() if isinstance(step.get("with"), dict) else ():
        if isinstance(value, str):
            scripts.append(value)
    return scripts


def _run_bodies(
    workflow: dict, repo_root: Path | None = None
) -> tuple[list[tuple[str, str, str | None]], list[tuple[str, str]]]:
    """Every `run:` script reachable from the workflow, plus every local action it could NOT read.

    ⛔ `uses:` IS WALKED TOO (#15284 review round 4, P2). A composite action's `run:` body can write
    `PIP_CONSTRAINT` to `$GITHUB_ENV` exactly as a step can, and the arm's own justification names
    actions as the KNOWN writer — so scanning only `steps[*].run` measured none of them. Local
    actions are resolved against `repo_root` (a `uses:` that is not a local path is a pinned remote
    action this gate cannot read, and is left alone). The returned third element names the action a
    body came from, so `_MERGING_ACTIONS` can allow the one legitimate writer.

    ⛔ BOTH METADATA FILENAMES, because GitHub accepts EITHER (`action.yml` or `action.yaml`) and
    this gate resolved only the first — which made a whole class of shadow INVISIBLE rather than
    refused. Measured (#15284, round 25 review, P2): one composite action whose `run:` writes
    `PIP_CONSTRAINT` to `$GITHUB_ENV`, identical bytes, exits 0 as `action.yaml` and names the
    divergence as `action.yml`. That is a FALSE PASS over the property
    `_MERGING_ACTIONS`' comment states as a guarantee ("Any OTHER local action that writes the
    variable is a shadow, and is refused"), so the filename is not a spelling detail here: a
    fail-open that a one-character rename selects is the class this gate exists to close.
    GitHub's own order is honoured — `action.yml` is read first, and `action.yaml` is tried only
    when it is absent — because that is what the RUNNER does: `actions/runner`'s
    `ActionManager.cs` loads `action.yml` when it exists and falls back to `action.yaml` otherwise.
    ⛔ An earlier cut of this paragraph gave the reason as "the platform refuses a directory carrying
    both", and that is FALSE (round-26 review, P3 — checked against the runner source, which has no
    such refusal; the docs list both formats and say nothing about a tree holding both). The order
    above is right for the opposite reason: the platform PREFERS `action.yml`, so mirroring the
    preference is what keeps this gate's answer identical to the platform's on a tree that carries
    both — and the wrong reason mattered, because it told a reader the ambiguous case was
    impossible and therefore needed no rule.

    ⛔ AND A DIRECTORY REACHED IS THE FLOOR, NOT THE CEILING (round-26 review, P2 — each of these
    was MEASURED at rc 0 before this arm existed, i.e. a shard of the same "invisible rather than
    refused" class):

      * a composite step's OWN `uses:` — a composite `decoy` whose single step is
        `- uses: ./.github/actions/inner`, with the `$GITHUB_ENV` write in `inner`. GitHub permits
        an inner `uses:` that is "defined in the same repository", so this runs in CI.
      * a local action whose body is not composite at all (`using: node20` with a `dist/index.js`
        that appends to `$GITHUB_ENV`, or `using: docker`). A static scan cannot read JS or a
        Dockerfile, and "I could not look" is not "nothing is there" — so it is a REFUSAL, which
        is the only fail-closed answer available to a reader that cannot read.
      * a JOB-level `uses:` naming a LOCAL reusable workflow, whose own workflow-scope `env:` can
        set `PIP_CONSTRAINT` in a file this gate does not walk.

    Further boundaries, stated so the scope list is not read as closed: a REMOTE action's own body
    is unread (only its inline `with:` values are scanned — see `_inline_with_scripts`), and a
    JOB-level `uses:` naming a REMOTE reusable workflow is likewise unreadable and is NOT refused,
    because this tree has three of them (all pinned to a tag) and refusing them would red it; what
    such a workflow can do to this job's environment is outside what a file-local gate can measure.

    The second return value is those refusals as `(where, why)`; the caller turns each into a
    violation. ⛔ A refusal list is NOT an exemption list: nothing may be filtered out of it.
    """
    bodies: list[tuple[str, str, str | None]] = []
    refusals: list[tuple[str, str]] = []
    for job_name, job in (workflow.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        job_uses = job.get("uses")
        if isinstance(job_uses, str) and job_uses.startswith("./"):
            refusals.append((
                f"the `{job_name}` job",
                f"calls the LOCAL reusable workflow `{job_uses}` — its own workflow-scope `env:` can "
                "set `PIP_CONSTRAINT` in a file this gate does not walk, so a step-scoped audit of "
                "the exporter proves nothing about the jobs it calls",
            ))
            continue
        for index, step in enumerate(job.get("steps") or [], 1):
            if not isinstance(step, dict):
                continue
            where = f"`{job_name}` step {index}"
            body = step.get("run")
            if isinstance(body, str):
                bodies.append((where, body, None))
            for script in _inline_with_scripts(step):
                bodies.append((f"{where} `with:`", script, None))
            uses = step.get("uses")
            if not isinstance(uses, str) or not uses.startswith("./"):
                continue
            if repo_root is not None:
                # ⛔ A LIST, not a set: it is the RECURSION STACK (round-29, see `_collect_action`).
                _collect_action(Path(uses[2:].rstrip("/")), repo_root, where, [], 1,
                                bodies, refusals)
    return bodies, refusals


#: Depth bound for the composite-action walk. GitHub lets a composite step `uses:` an action
#: "defined in the same repository", so the walk MUST recurse — but a chain of local actions is
#: attacker-shaped input, so a cycle and a runaway depth are both REFUSALS (fail-closed), never a
#: hang and never a silent stop.
_MAX_ACTION_DEPTH = 8


def _collect_action(
    action_dir: Path,
    repo_root: Path,
    where: str,
    path: list[str],
    depth: int,
    bodies: list[tuple[str, str, str | None]],
    refusals: list[tuple[str, str]],
) -> None:
    """Walk ONE local action directory: its readable `run:` bodies, or a refusal saying why not.

    Split out of `_run_bodies` so the recursion (a composite step may `uses:` another local action)
    is the same code at every level — a second copy at depth 2 is how the first one rots.
    """
    posix = action_dir.as_posix()
    # ⛔ `path` IS THE RECURSION STACK, NOT A WALK-WIDE VISITED SET (#15284, round-29 review P2 —
    # measured FALSE BLOCK). With a walk-wide set, the second visit to any action on ONE path was
    # reported as a self-reference, so a legitimate tree reddened the required `manifest-integrity`
    # job with a claim that was not true: a composite `uses:` the same local action twice (measured
    # rc 1, "references itself"), and a DIAMOND `decoy → a, b`, `a → inner`, `b → inner` (measured
    # rc 1 on `inner`). GitHub permits both; only a repeat on the CURRENT path is a cycle.
    if posix in path:
        refusals.append((where, f"`{posix}` references itself (a cycle through local actions: "
                                 f"{' -> '.join([*path, posix])}), so the bodies reachable from it "
                                 "are unbounded and unread"))
        return
    if depth > _MAX_ACTION_DEPTH:
        refusals.append((where, f"local actions nest deeper than {_MAX_ACTION_DEPTH} at `{posix}` — "
                                 "the bodies beyond that depth are unread"))
        return
    manifest = _action_manifest(repo_root / action_dir)
    if manifest is None:
        refusals.append((where, f"`{posix}` is a LOCAL action carrying neither `action.yml` nor "
                                 "`action.yaml`, so this gate cannot read what it runs"))
        return
    try:
        parsed = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError) as exc:
        refusals.append((where, f"`{posix}/{manifest.name}` could not be parsed ({exc.__class__.__name__}), "
                                 "so this gate cannot read what it runs"))
        return
    using = ((parsed or {}).get("runs") or {}).get("using")
    if using != "composite":
        refusals.append((where, f"`{posix}` runs `using: {using}`, not `composite` — its body is "
                                 "code this static scan cannot read, and an unreadable writer is not "
                                 "an absent one"))
        return
    path.append(posix)
    try:
        _collect_steps(posix, parsed, repo_root, where, path, depth, bodies, refusals)
    finally:
        # ⛔ THE STACK MUST UNWIND ON EVERY PATH, or the next branch of a diamond reads a stale
        # ancestor as a cycle — the same false block this change removes, one level down.
        path.pop()


def _collect_steps(
    posix: str,
    parsed: dict,
    repo_root: Path,
    where: str,
    path: list[str],
    depth: int,
    bodies: list[tuple[str, str, str | None]],
    refusals: list[tuple[str, str]],
) -> None:
    for step_index, inner in enumerate((parsed or {}).get("runs", {}).get("steps") or [], 1):
        if not isinstance(inner, dict):
            continue
        # ⛔ A COMPOSITE STEP'S `env:` IS A SCOPE, AND IT WAS NOT WALKED (#15284, round-27 review P2
        # — measured rc 0). `_env_scopes` says "every `env:` scope below the workflow one, so an
        # override cannot hide in a job or a step", but it only descends WORKFLOW steps; a composite
        # step's own `env:` applies to that step exactly as a workflow step's does, and a local
        # action every test job `uses:` is the most valuable place to put a decoy. Measured: adding
        # `PIP_CONSTRAINT: /tmp/evil.txt` to the ALREADY-EXISTING step-level `env:` of
        # `.github/actions/falkordb-provision` left the gate at rc 0.
        step_env = inner.get("env")
        if isinstance(step_env, dict) and "PIP_CONSTRAINT" in step_env:
            supplied = step_env["PIP_CONSTRAINT"]
            if not _accepted_value(supplied):
                refusals.append((
                    where,
                    f"`{posix}` step {step_index} sets `env: PIP_CONSTRAINT` to {supplied!r}, "
                    "overriding the workflow value for that step — pip would then resolve without "
                    "the pins while this gate stays green (#15284)",
                ))
        if isinstance(inner.get("run"), str):
            bodies.append((where, inner["run"], posix))
        for script in _inline_with_scripts(inner):
            bodies.append((f"{where} `with:`", script, None))
        inner_uses = inner.get("uses")
        if isinstance(inner_uses, str) and inner_uses.startswith("./"):
            _collect_action(Path(inner_uses[2:].rstrip("/")), repo_root, where, path,
                            depth + 1, bodies, refusals)


def _action_manifest(action_dir: Path) -> Path | None:
    """The local action's metadata file, in the RUNNER's order, or None when it carries neither.

    `actions/runner` loads `action.yml` when it exists and falls back to `action.yaml` otherwise,
    so "first that exists" mirrors the platform exactly. ⛔ An earlier cut of this docstring said a
    directory carrying BOTH is refused by the platform; it is not (round-26 review, P3, checked
    against the runner source), and the wrong reason is why the preference — not a refusal — is
    what this function must model.
    """
    for name in ("action.yml", "action.yaml"):
        candidate = action_dir / name
        if candidate.is_file():
            return candidate
    return None


def _env_scopes(workflow: dict) -> list[tuple[str, dict]]:
    """Every `env:` scope below the workflow one, so an override cannot hide in a job or a step."""
    scopes: list[tuple[str, dict]] = []
    for job_name, job in (workflow.get("jobs") or {}).items():
        if isinstance(job, dict):
            scopes.append((f"the `{job_name}` job", job))
            for index, step in enumerate(job.get("steps") or [], 1):
                if isinstance(step, dict):
                    scopes.append((f"`{job_name}` step {index}", step))
    return scopes


def parse_constraints(path: Path) -> tuple[dict[str, str], list[str]]:
    pins: dict[str, str] = {}
    problems: list[str] = []
    seen: dict[str, str] = {}
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = EXACT.match(line)
        if not match:
            problems.append(
                f"{path}:{lineno}: {line!r} is not an exact `name==version` pin — a range "
                "or a specifier would let the pip prefix drift again (#15284)"
            )
            continue
        name, version = normalise(match.group(1)), match.group(2)
        if name in seen:
            problems.append(
                f"{path}:{lineno}: duplicate pin for {name} (also line {seen[name]}) — "
                "one pin per package, or the resolver sees two truths"
            )
            continue
        seen[name] = lineno
        pins[name] = version
    return pins, problems


def parse_requirements(path: Path) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw or raw.startswith(("#", "-", " ")):
            continue
        match = REQ_LINE.match(raw)
        if match:
            out.setdefault(normalise(match.group(1)), set()).add(match.group(2))
    return out


def parse_lock(path: Path) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    current: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        name = LOCK_NAME.match(raw)
        if name:
            current = normalise(name.group(1))
            continue
        version = LOCK_VERSION.match(raw)
        if version and current is not None:
            out.setdefault(current, set()).add(version.group(1))
            current = None
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", default=".")
    args = parser.parse_args(argv)
    root = Path(args.repo_root).resolve()

    constraints_path = root / CONSTRAINTS
    if not constraints_path.is_file():
        print(f"::error::{CONSTRAINTS} is missing — the pip prefix then floats (#15284)", file=sys.stderr)
        return 1

    pins, problems = parse_constraints(constraints_path)
    if not pins and not problems:
        print(f"::error::{CONSTRAINTS} declares no pins — an empty constraint file is a no-op gate (#15284)", file=sys.stderr)
        return 1

    requirements = parse_requirements(root / REQUIREMENTS)
    lock = parse_lock(root / LOCK)

    for name, version in sorted(pins.items()):
        if name not in requirements:
            problems.append(
                f"{CONSTRAINTS}: pins {name}=={version}, but {REQUIREMENTS} does not pin {name} "
                f"— the exported artifact and the CI prefix would disagree (#494)"
            )
        elif version not in requirements[name]:
            problems.append(
                f"{CONSTRAINTS}: pins {name}=={version}, but {REQUIREMENTS} pins "
                f"{', '.join(sorted(requirements[name]))} — bump the constraint with the lock (#15284)"
            )
        if name not in lock:
            problems.append(
                f"{CONSTRAINTS}: pins {name}=={version}, but {LOCK} has no such package "
                f"— the lock is the single source (#494), not this file"
            )
        elif version not in lock[name]:
            problems.append(
                f"{CONSTRAINTS}: pins {name}=={version}, but {LOCK} pins "
                f"{', '.join(sorted(lock[name]))} — update {CONSTRAINTS} in the same commit that moves the lock"
            )

    for workflow in EXPORTING_WORKFLOWS:
        path = root / workflow
        if not path.is_file():
            problems.append(f"{workflow} is missing — it is declared as exporting {CONSTRAINTS}")
            continue
        text = path.read_text(encoding="utf-8")
        # ⛔ PARSE, NEVER SUBSTRING-MATCH. A substring test passes on a COMMENTED-OUT
        # export and on one demoted to a single step's `env:` — both leave the pins
        # applying to a subset (or to nothing) while this gate reports OK, which is the
        # false pass it exists to prevent (measured: `# PIP_CONSTRAINT: …` on
        # python-ci.yml returned OK before this arm parsed the YAML).
        # A duplicate top-level `env:` key is refused too: PyYAML keeps the LAST and
        # silently drops the others, so a second block is exactly how a real export
        # becomes a shadowed one.
        if len(re.findall(r"^env:", text, flags=re.MULTILINE)) > 1:
            problems.append(
                f"{workflow} declares more than one top-level `env:` — YAML keeps only the last, "
                f"so the export could be shadowed while this file still looks wired (#15284)"
            )
        try:
            parsed = yaml.safe_load(text)
        except yaml.YAMLError as exc:  # fail closed: an unparseable workflow proves nothing
            problems.append(f"{workflow} could not be parsed as YAML, so its export is unmeasured: {exc}")
            continue
        exported = ((parsed or {}).get("env") or {}).get("PIP_CONSTRAINT")
        if not _accepted_value(exported):
            problems.append(
                f"{workflow}: WORKFLOW-level `env: PIP_CONSTRAINT` is {exported!r}, which is not "
                f"{CONSTRAINTS} — the value is COMPARED, not searched: a path that merely contains "
                "the name (a `.bak`, a decoy tree earlier in the job) applies no pins while this "
                "gate reports coverage (#15284)"
            )
        # ⛔ THE OVERRIDE ARMS. A job- or step-scoped `PIP_CONSTRAINT` SHADOWS the workflow value
        # for that scope (and a `$GITHUB_ENV` write does so for the rest of the job), so the pins
        # would silently stop applying exactly where they are needed. Every scope is walked and any
        # value other than the accepted one is refused — the allow-list this mirrors is in
        # `tests/test_capstone_preregistration_9075.py::_SAFE_ENV_VALUES`.
        # ⛔ THE RUNTIME ARM. A `run:` body can write `PIP_CONSTRAINT` to `$GITHUB_ENV` (or unset it
        # inline), and that SHADOWS the workflow value for the rest of the job WITHOUT any `env:`
        # scope for the arms below to see — measured: a step doing
        # `echo "PIP_CONSTRAINT=$RUNNER_TEMP/decoy.txt" >> "$GITHUB_ENV"` reported OK, and so did
        # `env -u PIP_CONSTRAINT pip install -e .`. The tree's ONE legitimate writer is the
        # `install-cpu-torch` action, which is not a workflow file and now MERGES the inherited file
        # (`tests/test_install_cpu_torch_constraint_15284.py` pins that), so no `run:` body in a
        # workflow has any business touching this variable.
        # ⛔ A LOCAL ACTION THIS GATE COULD NOT READ IS A DIVERGENCE, NOT A PASS (round-26 review,
        # P2: a nested composite shadow, a `using: node20` body writing `$GITHUB_ENV`, and a
        # job-level local `uses:` each measured rc 0). The arm below can only refuse a writer it can
        # SEE; anything it cannot see is reported here, because "unread" and "clean" are the same
        # exit code to every caller of this script and that is the fail-open.
        run_bodies, unread_actions = _run_bodies(parsed or {}, root)
        for where, why in unread_actions:
            problems.append(f"{workflow}: {where} {why}")
        for where, body, action in run_bodies:
            if action is not None and action in _MERGING_ACTIONS:
                # ⛔ EXEMPT THE BLOCK, NOT THE FILE (#15284 review round 5, P2). Keying the
                # exemption on the action's PATH exempted every body in it, so a second shadow
                # added anywhere else in `install-cpu-torch/action.yml` was measured rc=0 by this
                # arm AND invisible to the block test (which slices the merge). The exemption is
                # the slice itself, and its absence is a refusal rather than a silent pass.
                start = body.find(_MERGE_BLOCK_START)
                end = body.find(_MERGE_BLOCK_END, start)
                # ⛔ UNIQUENESS IS PART OF THE PROOF (#15284 review round 6, P2): `find` takes the
                # FIRST occurrence, so ONE comment line above the block that merely quotes the
                # sentinel text makes the cut swallow everything from that comment through the real
                # end marker — a decoy sentinel hid a `$GITHUB_ENV` write at rc=0. A second
                # sentinel is a refusal, not a guess.
                if (
                    start == -1
                    or end == -1
                    or body.count(_MERGE_BLOCK_START) != 1
                    or body.count(_MERGE_BLOCK_END) != 1
                ):
                    problems.append(
                        f"{workflow}: {where} uses {action}, which this gate exempts ONLY because it "
                        "MERGES the inherited constraint — but its merge block is missing or AMBIGUOUS "
                        "(the sentinels must appear exactly once), so nothing about it is verified (#15284)"
                    )
                    continue
                # The slice itself writes `PIP_CONSTRAINT` by design (it MERGES the inherited
                # file); it is pinned behaviourally by its own suite, so it is REMOVED from the scan
                # while everything else in the same action is still scanned.
                # ⛔ CUT WHERE THE SUITE CUTS, NOT TO THE END OF THE SENTINEL LINE (#15284, round-28
                # review P2 — measured). This removed `body[start:` to the newline AFTER the end
                # sentinel; `tests/test_install_cpu_torch_constraint_15284.py::_merge_block` slices
                # `body[start:end]`, i.e. only up to the sentinel's START. The gap between those two
                # cuts was a blind spot BOTH instruments share: a shadow appended to the sentinel line
                # (`echo "Pinned torch==…"; echo "PIP_CONSTRAINT=/tmp/evil.txt" >> "$GITHUB_ENV"`)
                # measured gate rc=0 and a green suite, while in CI that line runs and its write is
                # the LAST `PIP_CONSTRAINT=` in `$GITHUB_ENV`, so it wins for the rest of the job.
                # Keeping the sentinel line in the scan costs nothing: after quote-stripping it is
                # prose (it merely PRINTS the path).
                body = body[:start] + body[end:]
            for line_no, code in _logical_code_lines(body):
                shadow = _shadow_reason(code, body)
                if shadow is None:
                    continue
                problems.append(
                    f"{workflow}: {where} {shadow} (line {line_no}: {code[:120]!r}) — it shadows "
                    "the workflow value for the rest of the job with every YAML `env:` scope "
                    "clean, so the pins stop applying exactly where they are needed and this gate "
                    "still reports coverage (#15284)"
                )

        for where, scope in _env_scopes(parsed or {}):
            env_here = scope.get("env") or {}
            # ⛔ PRESENCE, not truthiness: `PIP_CONSTRAINT: null` (or `~`) is a declaration that
            # SHADOWS the workflow value with the variable set to nothing, and `.get()` reports it
            # identically to an absent key — measured rc=0 for both spellings while `''` reddened.
            if "PIP_CONSTRAINT" not in env_here:
                continue
            value = env_here["PIP_CONSTRAINT"]
            if _accepted_value(value):
                continue
            problems.append(
                f"{workflow}: {where} sets `PIP_CONSTRAINT` to {value!r}, overriding the workflow "
                f"value for that scope — pip would then resolve without the pins while this gate "
                "stays green (#15284)"
            )

    if problems:
        for problem in problems:
            print(f"::error::{problem}", file=sys.stderr)
        print(
            f"pip-constraints gate: FAILED with {len(problems)} divergence(s). "
            f"The lock is the single source (#494); {CONSTRAINTS} is a consumer of it.",
            file=sys.stderr,
        )
        return 1

    print(
        "pip-constraints gate: OK — "
        + ", ".join(f"{name}=={version}" for name, version in sorted(pins.items()))
        + f" agree with {REQUIREMENTS} and {LOCK}, and {len(EXPORTING_WORKFLOWS)} workflow(s) carry them "
        "at WORKFLOW scope as PIP_CONSTRAINT"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
