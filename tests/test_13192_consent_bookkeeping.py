"""#13192 — a failed LEDGER RESOLVE must not redden a GREEN drift reading.

The drift monitor has three stable titles (one per finding: MISMATCH, HALF
configured, could-not-verify) and a GREEN reading (`rc=0`, i.e. the two halves
`AGREE`) resolves all three. The ledger substrate
(`.github/scripts/auto-file-issue.sh`, `af_resolve`) returns 1 when its dedupe
search can only answer `__ERR__`, and it states the contract the CALLER must
apply:

    "The CALLER decides severity: a red run may fail loudly, a green run must
     not be reddened by bookkeeping."

These tests execute the real step script as shell (offline: `gh` is a stub, the
body is never posted) against the shapes that matter:

1. **A green reading stays green** when the ledger search fails, and the failure
   is still VISIBLE — `::warning::` on the run page, the substrate's own reason
   preserved in the log.
2. **The remaining titles are still attempted** after one fails. `af_resolve`
   fail-closes per title, so a short-circuit leaves a *resolved* finding's issue
   OPEN forever — the silent direction of the same bug.
3. **A red reading still fails loudly**, because on that path the failing run IS
   the alert. The fix must not be reachable from it.
4. **The warning an operator reads says the right thing** — pinned on the meaning,
   not on a spelling: the AFTER-close partition (a note that exists is not a note
   that is missing, or the operator posts a duplicate) and the pre-close retry
   split (a credential fault is not a tick you can wait for). On a green reading
   the `[ledger]` line and this warning are all the operator gets.

⛔ The runner invokes `run:` as **`bash -e {0}`** — bash's BINARY, `sh`'s ARG
FORMAT — because this workflow declares no `shell:` key. `ScriptHandler.cs`
sets `shellCommand = "sh"` on the default arm and only resolves the binary
with `Which("bash", …)`; the arg format then comes from
`ScriptHandlerHelpers._defaultArguments["sh"]`, which is `-e {0}`.
`--noprofile --norc -e -o pipefail {0}` is the `shell: bash` form (what you get
only when a step SAYS `shell: bash`), and it is STRICTER than what runs here:
modelling `pipefail` would red a test on a future `… | head` that CI passes,
which is the over-block direction. So the harness below runs `bash -e -c`.
`-e` is the part that is real, and it is what the runner sets — but it is NOT
what kills the bare-call mutant, and saying so would be a false claim in the
docstring of the test that exists to stop exactly that. Under a plain
`bash -c` harness (no `-e`) the pre-fix body still reds MOST of these pins,
because the visibility and warning-count pins grade what reached the log, not the
exit status — and the count is deliberately NOT restated here: it moves with every
pin added, and a carried per-head count is the class
`test_the_fast_shards_header_block_states_the_measured_emission` reds elsewhere.
Where `-e` does matter, it is only the `returncode` assertion that is defeated, and
the one pin that flips is
`test_every_title_is_still_attempted_after_one_fails` — which then PASSES, because it has
no visibility assertion of its own (`test_a_failed_ledger_search_does_not_red_a_green_sweep`
is the pin whose `returncode` assertion is defeated AND which reds anyway, at
`assert "::warning::" in _streams(done)`). So the harness models `-e` because the
runner does, and the mutant is killed by the pins either way — a weaker claim
than the one this sentence used to make.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import unquote

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "consent-key-drift.yml"

#: The substrate refuses to run without `gh` AND `jq` (`af_have_gh`) — `gh` is stubbed
#: below, `jq` is not. Without a skip guard a `jq`-less box makes these pins fail with
#: messages that misdiagnose the cause ("never ran", "dropped entirely") when the true
#: reason is a missing dependency. Same guard the repo's other substrate tests carry
#: (`test_10951_population.py`, `test_fly_secret_declaration_report.py`).
pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None,
    reason="the ledger substrate parses `gh api` output with jq (af_have_gh)")

STEP_PREFIX = "Auto-file the drift"

# The three stable titles are the dedupe keys; a mutation that drops one is how
# a resolved finding is left OPEN forever (the substrate fail-closes per title).
TITLES = ("different keys (#10488)", "only HALF configured (#10488)",
          "could not be verified (#10488)")


def _doc() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _script() -> str:
    for step in _doc()["jobs"]["check"]["steps"]:
        name = step.get("name", step.get("uses", "?"))
        if "run" in step and name.startswith(STEP_PREFIX):
            return step["run"]
    raise AssertionError(f"no run step starting with {STEP_PREFIX!r}")


#: EVERY legal bash function-definition opener, as ONE alternation. The `kw` arm needs the
#: `function` keyword, the `bare` arm needs a `()` pair — so a `do {`-shaped line is still not
#: read as a definition.
_FN_DEF_RE = (r"(?m)^[ \t]*(?:function[ \t]+(?P<kw>[A-Za-z_][A-Za-z0-9_]*)"
              r"[ \t]*(?:\([ \t]*\))?[ \t]*\{"
              r"|(?P<bare>[A-Za-z_][A-Za-z0-9_]*)[ \t]*\([ \t]*\)[ \t]*\{)")


def _fn_opener(name: str) -> re.Pattern[str]:
    """A regex matching ANY of bash's legal `name` function-definition spellings.

    ⛔ ONE IMPLEMENTATION, ALL FOUR SPELLINGS (#15022 review cycle 13, P1 — MEASURED).
    Bash accepts `name() {`, `name () {`, `name(){`, `function name {` and
    `function name() {`; a literal `startswith(f"{name}() {{")` recognises ONE. MEASURED:
    respelling the real definition as `resolve_ledger () {` or `resolve_ledger(){` — both
    `bash -n` clean and behaviourally identical — red FIVE pins with "the step defines no
    `resolve_ledger() {` shell function". That is a false BLOCK on a semantics-free edit,
    the direction this file names as unacceptable, and it is the same class the pin closes
    for `}  # comment`, `fi  # comment` and a re-indented arm.
    """
    return re.compile(
        rf"(?:function\s+)?{re.escape(name)}\s*(?:\(\s*\))?\s*\{{")


def _fn_definitions(text: str):
    """Yield `(name, match)` for every bash function definition, in ANY legal spelling.

    ⛔ THE SPELLING SET IS SINGLE-SOURCED (#15022 review cycle 13, P1 — MEASURED). Two
    other `re.finditer(r"^name() {")` enumerations existed besides `_fn_opener` and carried
    the same hole, with two different severities:

    * the definition-span exclusion skipped the `function …` spellings, so the helper's own
      body call counted as an entry point — a false BLOCK;
    * the RESOLVER-NAME tracker skipped them too, so a call to such a helper from outside
      the green arm went unreported — a false PASS, the fail-open direction.

    Yielding from one enumerator makes a future spelling fix impossible to land in one site
    and miss another.
    """
    for m in re.finditer(_FN_DEF_RE, text):
        yield (m.group("kw") or m.group("bare")), m


def _bash_fn_char_span(text: str, name: str) -> tuple[int, int]:
    """The [start, end) CHARACTER span of a `name() { … }` function in the step text.

    ⛔ BRACE-DEPTH DERIVED, NEVER INDENTATION-DERIVED (#15022 review cycle 4, P2 —
    MEASURED). Three arms drive the EXTRACTED `resolve_ledger`, and the first cut located
    its end as "the first `}` at the definition line's own indent". That rule is correct on
    today's text and wrong in BOTH directions on shapes that are ordinary bash:

    * TOO SHORT — an inner `{ … } >file` brace group at the definition's indent closes the
      span early. Measured: a 5-line span of a 107-line function, so the three extraction
      arms died with `bash: -c: line 9: syntax error: unexpected end of file` — the same
      "traceback blames the test, not the edit" symptom this helper exists to remove.
    * TOO LONG — hoisting the definition above the guard while de-indenting only the
      SIGNATURE (what a paste-with-autoindent edit produces; the body keeps its indent)
      ran the span out to `} > "$body"` at indent 0. Measured: 207 lines, swallowing the
      green arm and all three real calls — after which the pin reddened with "NO
      ledger-resolve entry point sits inside the green arm", a diagnosis measurably FALSE
      about that artifact.

    A brace walk is immune to both, and a brace walk is what this file ALREADY trusted on
    `origin/main` — `test_a_broken_log_stream_cannot_abort_the_green_arm`, the arm this diff
    converted; that walk is now this helper's ONLY implementation, so the two cannot
    diverge (#15022 review cycle 4, P3). It is exact
    on this function because EVERY brace in `resolve_ledger`'s body belongs to a balanced
    `${…}` expansion — `${line//$'\r'/}` (twice: once in code and once inside a `#`
    comment), `${line//'##['/'# #['}`, `${line#::error::}`, `${line}` and `${rc}`.

    Residual, stated rather than hidden: an UNBALANCED brace inside a quoted string or a
    `#` comment would fool the walk, and one of the pairs above does sit inside a comment
    — it is balanced, which is why the walk survives it. A future UNBALANCED one is caught
    loudly: a mis-derived span leaves an extraction arm running a fragment, so it fails with
    a bash syntax error or a named assertion rather than passing silently.
    """
    # ⛔ THE DEFINITION IS NOT FOUND ON A COMMENT LINE (#15022 review cycle 8, P2 —
    # MEASURED). `text.find(f"{name}() {{")` matched a doc COMMENT naming the signature
    # (`# resolve_ledger() { } wraps the substrate call`) and extracted `resolve_ledger()
    # { }` instead of the function, so five pins reddened with "the guard is gone" — a
    # diagnosis measurably false about the artifact. Documenting a bash function as
    # `name() { … }` is the natural spelling and this file's own style.
    # ⛔ THE MECHANISM IS THE LINE ANCHOR, NOT A COMMENT TEST (#15022 review cycle 9, P2 —
    # MEASURED). `strip().startswith(signature)` already excludes comments, because a
    # comment's stripped form begins with `#`. An earlier cut ALSO carried
    # `not ln.lstrip().startswith("#")`: provably unreachable, and a "⛔" marker on dead
    # code tells the next reader the comment skip is what protects them when it is not.
    lines_kept = text.splitlines(keepends=True)
    offsets, _acc = [], 0
    for _ln in lines_kept:
        offsets.append(_acc)
        _acc += len(_ln)
    start = next((offsets[i] for i, ln in enumerate(lines_kept)
                  if _fn_opener(name).match(ln.strip())), None)
    assert start is not None, (
        f"the step defines no `{name}()` shell function in ANY of bash's legal spellings "
        f"(`{name}() {{`, `{name} () {{`, `{name}(){{`, `function {name} {{`, "
        f"`function {name}() {{`) — the span this helper derives "
        "is unreadable, so no verdict resting on it is evidence")
    depth, i = 0, text.index("{", start)
    while i < len(text):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return start, i + 1
        i += 1
    raise AssertionError(
        f"`{name}()` at character {start} never closes its brace — the span this helper "
        "derives is unreadable, so no verdict resting on it is evidence")


def _bash_fn_line_span(lines: list[str], name: str) -> tuple[int, int]:
    """The [first, last] LINE indices of a `name() { … }` shell function in the step."""
    text = "\n".join(lines)
    start, end = _bash_fn_char_span(text, name)
    return (text.count("\n", 0, start), text.count("\n", 0, end - 1))


def _bash_fn_close_tail(lines: list[str], name: str) -> str:
    r"""What follows the closing `}` on its OWN line — blank or a comment means inert.

    ⛔ THE CLOSE LINE IS ONLY *MOSTLY* INSIDE THE DEFINITION (#15022 review cycle 4, P2 —
    MEASURED). The definition ends AT the `}`, not at the end of its line, so the tail is
    only inert when nothing executable is written there. Both extremes are wrong and both
    were measured against a hoisted definition:

    * drop the WHOLE line -> `} ; resolve_ledger "$drift_title" "RED-ARM"` is swallowed.
      This pin reported GREEN where origin/main reported RED — a strict loss of
      discriminating power in the very check whose docstring promises it catches a resolve
      outside the arm whatever its spelling.
    * drop NOTHING -> the false BLOCK returns on a trailing comment
      (`} # end resolve_ledger`), which is the shape this helper was added to accept.

    So the caller drops the close line only when this tail is blank or opens a comment
    — AND the line does not continue. ⛔ A `\` AT THE END OF A COMMENT DOES NOT CONTINUE
    THE LINE (#15022 review cycle 6, P1 — MEASURED): bash ends a `#` comment at the
    PHYSICAL newline, so `} # note \` followed by `resolve_ledger …` on the next line RUNS
    the resolve. Calling that close line inert dropped the continuation-joined line — a
    live resolve outside the green arm, reported GREEN by this pin where `origin/main`
    reports RED. That is the fail-OPEN direction, which this file forbids.
    """
    text = "\n".join(lines)
    _start, end = _bash_fn_char_span(text, name)
    nl = text.find("\n", end - 1)
    return text[end:] if nl == -1 else text[end:nl]


def _resolve_ledger_fn_text(step_text: str) -> str:
    r"""The `resolve_ledger() { … }` definition, delimited by its BRACES.

    ⛔ NO HARD-CODED CLOSING BRACE, AND NO INDENTATION RULE EITHER (#14969 review, P2;
    #15022 review cycle 4, P2 — MEASURED). Locating the end with
    `step_text.index("\n  }\n", start)` assumes the brace sits at exactly two spaces of the
    YAML-parsed script, so a semantics-free `+2` re-indent of the green arm raised
    `ValueError: substring not found` — a false BLOCK whose traceback blamed the test
    rather than the cosmetic edit. An INDENTATION-derived end (the first `}` at the
    definition line's own indent) replaced that and was wrong in BOTH directions: an inner
    `{ … } >file` group at the same indent closed the span early (5 lines of 107, then
    `bash: syntax error`), and a hoist that de-indented only the SIGNATURE ran it out past
    the definition (207 lines, ending on `} > "$body"`). `_bash_fn_char_span` walks brace
    depth, so both survive. Every arm that needs the definition uses THIS function, so the
    extractor is graded ONCE — rows (g1)/(g2) of
    `test_the_red_arm_scan_is_graded_on_crafted_inputs` — instead of restated.
    """
    start, end = _bash_fn_char_span(step_text, "resolve_ledger")
    return step_text[start:end]


_GREEN_ARM_GUARD = 'if [ "${RC:-}" = "0" ]; then'

#: Bash cannot see a SPACE, A QUOTE STYLE OR `=` vs `==` IN A `[ … ]` TEST, so the arm's start
#: is matched on the test's MEANING and not on this constant's spelling (#15023 review round
#: 15, P2 — MEASURED). The start used `ln.strip().startswith(_GREEN_ARM_GUARD)`, so a deleted
#: space (`… ];then`), `[ "${RC:-}" == "0" ]`, an unquoted `0`, swapped operands, or `then`
#: moved to its own line each red **67 of 106 pins** with "the green arm's gate
#: unrecognisable" — a false BLOCK on an edit `bash -n` accepts and which changes no argv.
#: That is the identical defect `_fn_opener` was written to kill one reader over, and the
#: docstring below already claimed "DERIVED, NEVER A CONSTANT". `_GREEN_ARM_GUARD` stays as
#: the CANONICAL spelling for messages; detection goes through this predicate.
#:
#: ⛔ SINGLE QUOTES ARE **NOT** SEMANTICS-FREE (#15023 review round 16, P2 — MEASURED).
#: `if [ '${RC:-}' == '0' ]` suppresses expansion, so bash compares the LITERAL text to `0`
#: and the green arm NEVER RUNS: `bash -c 'RC=0; if [ '\''${RC:-}'\'' == "0" ]; then echo
#: ARM-RUNS; else echo ARM-DEAD; fi'` → `ARM-DEAD`. ⛔ THIS DETECTOR STILL RECOGNISES IT — it
#: strips both quote characters (`:309`) — and that is HARMLESS, not a claim that the edit is
#: semantics-free (#15023 review round 18, P3 — MEASURED): with the step's guard rewritten to
#: the single-quoted form the span is derived identically and the RED-arm pins still pass,
#: while the ELEVEN green-reading runtime pins red, because the arm is dead and the green
#: path never runs. So the tolerance list above is about spellings bash cannot observe, and
#: this paragraph is the note that single quotes ARE observable — the red comes from the
#: green-reading pins, not from guard detection. An earlier cut of this paragraph claimed the
#: detector REFUSED the single-quoted form; it does not, and a prose claim about behaviour the
#: code lacks is what this file refuses elsewhere.
_GREEN_ARM_GUARDS = (
    "if[${RC:-}=0];then", "if[${RC:-}==0];then",
    "if[0=${RC:-}];then", "if[0==${RC:-}];then",
)


#: ⛔ `then` ON ITS OWN LINE IS TOLERATED — the earlier "declared limit" was STALE (#15023
#: review round 16, P3 — MEASURED at `11e86348`: **1 failed / 105 passed**, and the failure was
#: the crafted-row VACUITY guard, not an arm-slice mis-derivation: the span is derived
#: correctly and a red-arm resolve after it is still `outside`). At THIS head both pins pass
#: on that spelling, MEASURED, so the limit is GONE rather than re-worded — a declared gap
#: that no longer exists is the same defect as an undeclared one.
#: ⛔ AND SO ARE `test` / `[[ … ]]` / `-eq` — the three semantics-free respellings bash cannot
#: observe, which red 67 of that head's pins EACH until round 19 normalised them (#15023 review
#: round 19, P2/B — MEASURED at `f1bca768`). They are GRADED by row (u), not merely tolerated by
#: this note.
def _is_green_arm_guard(line: str) -> bool:
    """Is this line the step's `RC == 0` guard, under any semantics-free spelling?

    Tolerated, each MEASURED while the literal `startswith` red 67 of that head's pins: `… ];then`
    (a deleted space), `[   "${RC:-}"   ==   "0"   ]` (wide spacing, `==`), an
    UNQUOTED `0`, a SWAPPED operand order, `then` on its own line, and — since round 19 —
    the three SEMANTICS-FREE respellings a maintainer might reach for: `test …` for `[ … ]`,
    `[[ … ]]` for `[ … ]`, and `-eq` for `=`. ⛔ THOSE THREE RED 67 OF THAT HEAD'S PINS EACH
    BEFORE THIS NORMALISATION (#15023 review round 19, P2/B — MEASURED at `f1bca768`: `67
    failed / 39 passed` per spelling, every failure "the green arm's gate unrecognisable",
    while bash cannot observe the edit). ⛔ **THOSE NUMBERS ARE PER-HEAD, NOT RESTATED AS
    CURRENT** (#15023 review round 22, P3/B — MEASURED): this docstring used to read
    "MEASURED at 106 passed" without citing a head, and the suite is larger than that now.
    The file's own rule is that a carried per-head count is the defect and the ROW is the
    authority, so the head is cited and the present size is deliberately not asserted here.
    ⛔ SINGLE QUOTES are
    NOT tolerated and must not be listed here: `'${RC:-}'` suppresses expansion, so bash
    compares the literal to `0` and the green arm never runs — a BEHAVIOUR change, where this
    predicate deliberately refuses only spellings bash cannot observe.
    """
    _sq = re.sub(r"\s+", "", line.split("#", 1)[0])
    _sq = _sq.replace('"', "").replace("'", "")
    # ⛔ SEMANTICS-FREE RESPELLINGS ARE NORMALISED, NOT REFUSED (#15023 review round 19,
    # P2/B — MEASURED). See the docstring: each of these three red 67 of that head's pins.
    _sq = _sq.replace("[[", "[").replace("]]", "]").replace("-eq", "=")
    # `test …` is `[ … ]` to bash, but the squeezed form has no `[` and no closing `]`, so
    # both are supplied — the predicate compares against the bracketed bases below.
    _sq = _sq.replace("iftest", "if[")
    if _sq.startswith("if[") and "]" not in _sq:
        _head_, _sep_, _tail_ = _sq.partition(";")
        _sq = _head_ + "]" + _sep_ + _tail_
    _sq = re.sub(r"\[x(?=\$)", "[", _sq)       # the `[ "x${V}" = "x0" ]` idiom
    _sq = re.sub(r"=x0(?=[\];]|$)", "=0", _sq)
    for _base in _GREEN_ARM_GUARDS:
        _head = _base[: -len("then")]
        # `then` may be written on the NEXT line (`if [ … ]; ` then `then`), which bash
        # accepts and which moves nothing — so a bare test with or without its `;` counts.
        if _sq in (_base, _head, _head.rstrip(";")):
            return True
    return False

#: A bash `if` is a RESERVED WORD only when it can begin a command — unquoted and followed
#: by whitespace or end-of-line (`bash(1)`: reserved words are recognised "in their proper
#: grammatical position", not by textual match; a `case` pattern `if)` is therefore not the
#: keyword). Position on the PHYSICAL line is NOT part of that rule: `x=1 && if …` opens a
#: real block, and this scan refuses that shape rather than guessing (see
#: `_green_arm_line_span`).
_IF_OPENER_RE = re.compile(r"\bif(?=\s|$)")
#: ⛔ AN OPENER MUST BE IN COMMAND POSITION, AND THE SEPARATOR SET ALONE **CANNOT** DECIDE IT
#: (#15023 review rounds 27-28, P0/A — MEASURED). Two rounds of widening a prefix regex failed
#: for the same reason: a regex over the prefix cannot tell a RESERVED WORD from an ARGUMENT of
#: the same word. `echo else if`, `echo do if`, `echo then if`, `echo { if` all end a prefix
#: with `else`/`do`/`then`/`{` — so every member you add to the set is also an argument you just
#: admitted. Round 27 shipped `(?:^|[;&({]|\bthen\b|\bdo\b|\belse\b)\s*$` and it still
#: counted the argument `if` in `if true; then echo else if ; fi` (bash rc 0), inflating the
#: derived depth by +2; two here-document `fi` BODIES absorbed the inflation and pushed the
#: arm's end five lines past its real one, so a literal-path substrate `resolve` below the
#: guard was classified INSIDE, the pin read GREEN, all 155 rows passed, and the stub received
#: `resolve --title t --why w` on the RED reading. That is the #2140 false PASS, reopened by a
#: line that changes no argv.
#:
#: ⛔ SO THE PREDICATE IS **RECURSIVE**, NOT A REGEX: command position is decided by stripping
#: the word or separator immediately before the `if` and asking the same question of what
#: remains — `then`/`do`/`else`/`(`/`{` are in command position only if THEY are, and a `;` or
#: `&` terminates a command list, so the next word starts a command. Anything else is an
#: argument. `_CMD_POSITION_WORDS` holds the words; nothing else is a by-text match.
#: ⛔ RECOGNITION IS WHAT IT IS, AND AN UNRECOGNISED SHAPE IS **NOT** AN OPENER. The set of
#: real command-position words this predicate declines is NOT exhausted by the two obvious
#: ones: `$(if …)` and `! if …`, but also `elif`, `while`, `until` and `time` all put a real
#: `if` in command position (`bash -n -c 'time if true; then :; fi'` rc 0; likewise
#: `while if true; then :; fi; do break; done`), and none of them is in
#: `_CMD_POSITION_WORDS`. ⚠️ UNDERCCOUNTING IS **NOT** FAIL-CLOSED IN GENERAL, AND ROUNDS 29
#: AND 31 BOTH GOT THIS WRONG IN THIS COMMENT (#15067 review round 32, P2/B — MEASURED with
#: BOTH halves). A missed opener moves the derived end EARLIER only when nothing else supplies
#: the landing site; a missed CLOSER moves it LATER, and the two COMBINE. Measured, two edits,
#: `bash -n` rc 0: the arm's nested `fi` spelled `fi && true` (a closer this scan does not
#: read) plus one `time if …` on the RED arm (an opener it does not read) gave span
#: `(48, 271)` — the red arm's own `fi` — with `inside=[199,200,201,204]`, `outside == []`
#: (GREEN), while the RC=1 run's stub received `resolve --title … --why RED-ARM`. That mutant
#: DOES red two adjacent rows, so it is not an end-to-end false PASS — but the sentence that
#: told a reader undercounting can never be fail-open is what stops anyone looking for the
#: conjunction, and it was false. (⛔ AND THE EARLIER "DOES red two adjacent rows" WAS
#: ITSELF WRONG — round 34 measured ONE failing row,
#: `test_a_nested_one_line_else_INSIDE_the_arm_is_not_the_guards`, and it reds because the
#: derived `_end` MOVED, not because the hazard was seen: the red-arm pin passed.) Round 29's
#: `time if …` truncation measurement
#: (`(49, 51)` against a real 203) still reproduces, and round 28's "REFUSES loudly" was
#: false too. Overcounting is the fail-open direction and is what every member above is
#: measured against.
_CMD_POSITION_WORDS = ("then", "do", "else")

#: ⛔ A TERMINATOR IS A TERMINATOR ONLY **OUTSIDE** A CONDITION, AN ARITHMETIC EXPRESSION AND A
#: `case` PATTERN LIST (#15023 review round 29, P0/A — MEASURED). Round 28 returned `True` for
#: any prefix ending in `;`/`&`/`|`, and that is false in three bash contexts where the very
#: same characters are OPERATORS, so the token after them is an OPERAND, not a reserved word:
#:
#:     if [[ 1 == 1 && if ]]; then :; fi          bash -n rc 0, `if` is a string OPERAND
#:     if (( 1 && if )); then :; fi               bash -n rc 0, `if` is an arithmetic VARIABLE
#:     x=if; case $x in a| if ) echo HIT;; esac   prints HIT — `if` is a CASE PATTERN
#:
#: Each one was a +1 depth inflation with bash's delta at 0, and one arm line of that shape plus
#: one here-document `fi` BODY carried the derived arm over the resolve on the RED arm: scan
#: `outside == []` (GREEN), `bash -n` rc 0, and the stub received `resolve --title t --why w`.
#: ⛔ SO THE PREFIX IS SCANNED FOR CONTEXT FIRST, AND **AN UNCLOSED CONTEXT ON THE SAME LINE
#: MEANS "NOT COMMAND POSITION"** — inside `[[ … ]]`, `(( … ))` or a `case` pattern list, nothing
#: the word list says applies. The gate is deliberately blunt: any `[[`/`((`/`case` our own
#: counting cannot pair up declines the opener, which is the fail-closed direction (see
#: `_green_arm_line_span`).
#: ⚠️ **AND IT IS PER PHYSICAL LINE, WHICH IS AN OPEN RESIDUAL — DECLARED, NOT CLOSED** (#15067
#: review rounds 30 and 32, P2/A + P3/B — MEASURED, and round 30's numbers did not reproduce).
#: `_green_arm_line_span` hands this predicate ONE LINE at a time, so a context opened on an
#: EARLIER line is invisible to it. ⛔ WHAT IS ACTUALLY MEASURED, four insertions into the arm
#: at 0-index 154 (so bash's real end moves by the insertion length):
#:
#:     heredoc body `if true; then :` + `fi`   -> span 206, real 206   CORRECT (no hazard)
#:     heredoc body `if true; then :` only     -> AssertionError        refused (fail-closed)
#:     heredoc body `fi` only                  -> span 155, real 205   TRUNCATED
#:     `case "$x" in` / `  if ) : ;;` / `esac` -> AssertionError        refused (fail-closed)
#:
#: A body `fi` in the GREEN arm is a TRUNCATION (a false BLOCK: the end lands early, so red-arm
#: resolves are OUTSIDE). ⛔ BUT A BODY `fi` IN THE **RED** ARM IS THE FAIL-OPEN DIRECTION, AND
#: THE ROUND-32 TEXT HERE SAID THE OPPOSITE (#15067 review round 33, P1/A — MEASURED, both
#: halves). `_bash_code_text` blanks `#` comments and quoted spans only, never a heredoc BODY,
#: so a red-arm body `fi` is a closer the SCAN reads and bash never closes: with any net +1
#: offset the depth still reaches 0 at the guard's own `fi`, the walk runs on into the red arm,
#: and the arm's end lands on that body line. Two routes measured, `bash -n` rc 0 in both, the
#: RC=1 run's stub receiving `resolve --title t --why w`, `outside == []` (GREEN):
#:
#:     one `fi && true` at 0-idx 102 + `resolve` + `cat <<'EOF'` / `fi` / `EOF` -> span 206
#:     `cat <<'EOF'` / `if ) : ;;` / `EOF` at 0-idx 154 + the same red-arm tail     -> span 209
#:
#: ⛔ SO THE END-OF-LINES ASSERTION IS **NOT** A FAIL-CLOSED GUARD AGAINST A MISSED CLOSER: it
#: fires when nothing else supplies a landing site, and a red-arm heredoc body supplies one. The
#: suite reds this only through `test_the_red_arm_scan_is_graded_on_crafted_inputs`, and for an
#: unrelated reason (a hoist diagnosis); `test_no_ledger_resolve_is_reachable_from_a_red_reading`
#: passes on both artifacts. DECLARED, OPEN, category A, tracked as #15070. ⛔ THE FIX IS NOT A
#: WIDER REGEX HERE — it needs here-document and `case`-region awareness in the span reader, i.e.
#: the reader has to know where a heredoc BODY ends before it can decide what is code.
_CONTEXT_UNPAIRED_RE = re.compile(r"\[\[|\]\]|\(\(|\)\)|\bcase\b|\besac\b")


def _context_depth(prefix: str) -> int:
    """How many `[[`/`((`/`case` contexts this prefix leaves OPEN (negative = extra closers).

    Only ever used as `!= 0 -> not command position`, so an over-count is fail-closed.
    """
    depth = 0
    for m in _CONTEXT_UNPAIRED_RE.finditer(prefix):
        if m.group() in ("[[", "((", "case"):
            depth += 1
        else:
            depth -= 1
    return depth


def _in_command_position(prefix: str) -> bool:
    """Is the NEXT word in this prefix at the start of a command — not a command's argument?

    Recursive: `then`/`do`/`else` are reserved only where they themselves begin a command, so
    the question is asked again of the text before them. `;`, `&` and `|` end a command — but
    ONLY outside a `[[ … ]]`, a `(( … ))` or a `case` pattern list, where the same characters
    are operators and the next token is an operand (see `_context_depth`). Everything else — a
    bare word, the tail of an assignment, the `)` of a substitution — means the next word is an
    ARGUMENT.
    """
    s = prefix.rstrip()
    if not s:
        return True
    if _context_depth(s) != 0:
        # Inside a condition / arithmetic / pattern list: nothing here is a reserved word.
        return False
    if s.endswith(";") or s.endswith("&") or s.endswith("|"):
        return True
    for word in _CMD_POSITION_WORDS:
        if s.endswith(word):
            # ⛔ THIS GUARD IS LOAD-BEARING, AND ROUND 29 DELETED IT ON A FALSE MEASUREMENT
            # (#15067 review round 30, P0/A). Round 29 read its ungradedness as REDUNDANCY and
            # removed it; that was wrong. `dodo` ENDS IN `do`, so recursion strips `do` from
            # `dodo` and lands on `…else do`, strips `do`, and reaches `else` -> `;` -> True:
            #
            #     bash -n -c 'if true; then :; else dodo if ; fi'   rc 0   (1 block, not 2)
            #     bash -c  '… ; else dodo if ; fi; echo AFTER'      prints AFTER, rc 0
            #
            # MEASURED across the whole corpus of 22 tokens x depth-3 prefixes: deleting the
            # guard newly ACCEPTS 1437 prefixes and newly rejects ZERO — strictly one-directional,
            # i.e. strictly fail-open. End to end on the real step, `else dodo if ;` plus one
            # here-document `fi` body carried the arm's end three lines past the real one and
            # the pin read GREEN while the stub received `resolve --title t --why w`.
            # ⛔ SO IT STAYS, AND WHAT WAS ACTUALLY MISSING WAS A ROW: the three round-29 rows
            # (`echo dodo if`, `$do`, `_else`) pass IDENTICALLY with and without this guard —
            # they grade the recursion, not the guard's removal (they DO red on INVERSION, the
            # fail-open direction — #15067 review finding 2, P3/B, measured; see the matrix
            # comment). The shape that decides on REMOVAL is a word ENDING IN a reserved word
            # as a BRANCH BODY (`else dodo if ;`), and that row now exists and reds when this
            # branch is removed or inverted.
            head = s[: -len(word)]
            if head and (head[-1].isalnum() or head[-1] in "_$}"):
                # `echo dodo`, `$do`, `else dodo` — the word is an ARGUMENT or a name tail.
                return False
            return _in_command_position(head)
    if s.endswith("{") or s.endswith("("):
        return _in_command_position(s[:-1])
    return False


def _if_opens(code: str, m: re.Match[str]) -> bool:
    """Is this `if` token an OPENER — in command position — and not an argument?"""
    return _in_command_position(code[: m.start()])


#: A `fi` closes only when the rest of its STATEMENT is nothing or a `;`-separated tail
#: (`fi`, `fi; …`, `fi # …` — the comment is blanked before this runs). `fi )`, `fi|other)`
#: are `case` PATTERNS, and `fi && …` / `fi 2>/dev/null` are closers whose tail this scan
#: cannot attribute: none of them match here.
_FI_CLOSER_TAIL_RE = re.compile(r"\s*(?:;.*)?$")
#: ⛔ AND `fi` MUST BE IN **COMMAND POSITION** — AN ARGUMENT `fi` CLOSES NOTHING (#15023
#: review rounds 23–26, P1/A — MEASURED, and it took THREE rounds because each one fixed only
#: the members it happened to probe). `: fi; else`, `echo fi`, `x=fi`, `printf '%s\n' fi`,
#: `if true; then echo fi; fi` — in every one of these the first `fi` is an ARGUMENT to a
#: command that runs and returns, and the arm does not close there. Reading it as a closer
#: made the else-branch walk compute `_d_pre` 2 (or 0) instead of 1, so the guard's `else` was
#: never located and the pin certified GREEN while the recording stub received
#: `resolve --title t` — the #2140 hazard, reopened by a line that changes no argv.
#:
#: ⛔ THE SEPARATOR SET IS **ONLY** `;` `|` `&` AND THE START OF THE LINE, and that is a
#: MEASUREMENT, not a preference: an opener immediately followed by a REAL closer is
#: UNGRAMMATICAL bash, so any other member could only ever match an argument:
#:
#:     bash -c 'if true; then fi; fi'          -> rc 2   (so `then` is out)
#:     bash -c 'if true; do fi; fi'            -> rc 2   (so `do` is out)
#:     bash -c 'if true; then { fi; }; fi'     -> rc 2   (so `{` is out)
#:     bash -c 'if true; then ( fi ); fi'      -> rc 2   (so `(` is out)
#:     bash -c 'if true; then :; else fi'      -> rc 2   (so `else` is out — an EMPTY `else`
#:                                                         branch is a syntax error too)
#:
#: Every one of those members was shipped at some point in rounds 23–25 and each one left a
#: LIVE false PASS (`echo { fi; else …`, `echo .else fi; else …`, `echo then fi; else …`), all
#: with `bash -n` rc 0 on the mutant and the whole suite green. `echo {` alone is rc 0, so the
#: brace spelling needed no other trick.
#:
#: ⛔ `|` IS **NOT** IN THE SET EITHER, AND IT WAS THE ONE MEMBER NOBODY HAD MEASURED
#: (#15023 review round 27, P3/B — MEASURED). Deleting it left the suite green, because it is
#: DEAD IN BOTH DIRECTIONS in valid bash — and the reason is NOT "a pipeline element cannot be
#: a reserved word", which is FALSE and which the OPENER paragraph above measures the other way
#: (`true | if …` is rc 0). A `fi` is not a reserved word the parser is looking for there at
#: all, because a pipeline element that begins a command list cannot be a CLOSER:
#:
#:     bash -c 'if true; then : | fi'                      -> rc 2
#:     bash -c 'if true; then : | if false; then :; fi'    -> rc 2  (the `if` opens, no `fi` for it)
#:     bash -c 'true | if false; then :' + `fi`            -> rc 0  (the SAME `|`, opener side)
#:
#: so `|` belongs to the OPENER set and not to this one — that asymmetry is measured from both
#: ends, and it is why the two predicates are not one. The only argument spelling
#: (`case $x in a|fi) …`) fails `_FI_CLOSER_TAIL_RE` on its ` )` tail. `;` and `&` ARE live and
#: are graded: `if true; then : & fi; echo AFTER` prints `AFTER` (rc 0), and `: ; fi` is the
#: ordinary statement separator. (#15023 review round 29, P3/B — the earlier sentence here
#: contradicted the opener paragraph 57 lines above, in the same commit.)
#:
#: ONE predicate, used by the span reader AND both halves of the else-branch walk.
_CMD_POSITION_RE = re.compile(r"(?:^|[;&])\s*$")


def _fi_closes(code: str, m: re.Match[str]) -> bool:
    """Is this `fi` token a CLOSER, i.e. in command position with an attributably empty tail?"""
    return (_FI_CLOSER_TAIL_RE.match(code, m.end()) is not None
            and _CMD_POSITION_RE.search(code[: m.start()]) is not None)



def _parameter_expansion_end(line: str, i: int) -> int | None:
    r"""Index one past the `}` that ENDS the `${…}` starting at `line[i]`, or `None`.

    ⛔ THIS IS BASH'S EXTENT, NOT A BRACE COUNTER (#15067 review round 38, P1/A — MEASURED
    with `bash -c` as the primary source). bash ends a parameter expansion at the first `}`
    that is not escaped, not inside a quoted span, and not inside a nested `$(…)`/`${…}`:

        : ${x:-a{b}; fi; : }            -> bash ends at the `}` after `b`, so `fi` IS a closer
        : ${x:-$(echo }); fi; : }       -> bash ends at the LAST `}`, so `fi` is NOT code
        : ${x:-"}"}                     -> a quoted `}` does not end it
        : ${x:-${y:-}}                  -> the nested expansion ends first

    A bare `{` does NOT nest (the first line above). A brace counter gets both of the first
    two wrong, in OPPOSITE directions — one blanks a closer bash honours (widening the arm:
    the false PASS this pin exists to refuse), the other synthesises a closer (truncating).
    Anything this cannot resolve returns `None`, which the caller treats as UNREADABLE.
    """
    assert line.startswith("${", i), (line, i)
    j, n = i + 2, len(line)
    while j < n:
        ch = line[j]
        if ch == "\\":                      # outside quotes an escape hides one character
            j += 2
            continue
        if ch in "'\"":
            k = j + 1
            while k < n:
                if line[k] == "\\" and ch == '"':
                    k += 2
                    continue
                if line[k] == ch:
                    break
                k += 1
            if k >= n:
                return None
            j = k + 1
            continue
        if ch == "`":
            k = j + 1
            while k < n:
                if line[k] == "\\":
                    k += 2
                    continue
                if line[k] == "`":
                    break
                k += 1
            if k >= n:
                return None
            j = k + 1
            continue
        if line.startswith("${", j):
            _inner = _parameter_expansion_end(line, j)
            if _inner is None:
                return None
            j = _inner
            continue
        if line.startswith("$(", j):
            # ⛔ A BARE `(` IS A LITERAL CHARACTER INSIDE `${…}`, NOT NESTING (#15067 review
            # round 39, P0/A — MEASURED, end-to-end). `bash -c 'x=; echo "[${x:-a(b}]"'`
            # prints `[a(b]`: bash ends the expansion at the `}` right after `b`. Counting a
            # bare `(` as nesting made the extent run on to a LATER `)`, blanking real code —
            # including the guard's `else`, which `_guard_else_start` returns None for, so
            # every arm line read INSIDE and a red-arm `resolve` was certified GREEN. The
            # measured mutant (`: ${x:-a(b} ; else case q in x) echo } ;; esac` + a red-arm
            # resolve) gave span (48, 204), `outside == []`, the RC=1 stub receiving
            # `resolve --title t --why ELSE-BRANCH`, and the whole suite `165 passed`.
            #
            # ⛔ `case` COUNTS ONLY IN COMMAND POSITION, AND A PATTERN'S PARENS ARE NOT THE
            # SUBSTITUTION'S (#15067 review round 40, P1/B — MEASURED). Round 39 matched
            # `case` after any of ` \t;(&|`, which includes a plain SPACE — not command
            # position — so an ARGUMENT spelling opened a `case` bash never opens:
            # `$(echo case)` and `$(grep -c case "$f")` came back `None` although bash
            # prints `[case]` and `[]` for them, and the caller then raised "UNMATCHED
            # QUOTE" about a line whose quotes are balanced. And the IDIOMATIC pattern
            # spelling `case … in (x|y)` still incremented `_depth` on the pattern's `(`
            # while its `)` was suppressed, so the counts could never re-balance: refused
            # too. Both are REFUSED, never mis-blanked, so neither was a false PASS — what
            # they cost is a false DIAGNOSIS about the artifact, this file's own named
            # defect class.
            #
            # bash's grammar here, as measured (`bash -n` / `bash -c` are the primary source):
            #   * a `)` in a case PATTERN does not close `$(…)` — `$(case q in x) echo ;;
            #     esac)` is rc 0;
            #   * `(` opens NOTHING there — `case x in (x|y) …` is rc 0 and the trailing `)`
            #     is the pattern's terminator;
            #   * `esac` TERMINATES the case only where a pattern LIST would START. As a LATER
            #     alternative it is a literal pattern: `bash -n -c 'case x in a|esac) echo ;;
            #     esac'` is rc 0 and, EXECUTED, `bash -c 'case esac in a|esac) echo E ;; esac'`
            #     prints `E` — while `case x in esac|x) …` is rc 2 and `case x in (esac) …` is
            #     rc 0 (#15098 review round 2, P2 — MEASURED: the earlier "an ungrouped
            #     `esac` always closes" rule was FALSE on `a|esac)`; #15067 review round 41,
            #     P3 — MEASURED: an earlier version of THIS sentence attributed the `E` to a
            #     `bash -n` run, which prints nothing, so the claim was false as written);
            #   * a `case` word in PATTERN position is a pattern too (`case x in a|case) …`,
            #     rc 0), so inside a pattern list neither `|` nor `;;` starts a COMMAND — it
            #     starts another PATTERN (#15098 review round 2, P2 — MEASURED: treating them
            #     as command position opened a `case` bash never opens, and
            #     `${x:-$(case q in a|case) echo } ;; esac)}` computed 35 against bash's 45).
            k = j + 2
            _depth = 1
            _cases: list[str] = []      # phase of each OPEN `case`: await_in | pattern | body
            _first = False              # at the FIRST alternative of the current pattern list
            _cmd = True                 # at command position: a `case` keyword may open here
            #: `$( … )` regions open INSIDE a case PATTERN LIST. Their `)` closes the
            #: substitution, not the pattern list — a flat count read `$(case q in $(x)) …`
            #: as ending at `x)` (#15098 review round 4 / #15067 review round 40, P1/B).
            #: ⛔ THE OPENER IS GRADED BY
            #: `test_an_arithmetic_pattern_inside_a_case_keeps_the_extent`; the CLOSER is
            #: DECLARED UNOBSERVABLE ON PURPOSE (measured). Deleting
            #: the whole `)` branch below leaves every row green, and the ONE shape found that
            #: distinguishes it — `$(case q in $(x);; y) …` — is REJECTED by bash (`bash -n`
            #: rc 2 on the FILE form, rc 127 on `bash -n -c`, `syntax error near unexpected
            #: token ';;'` — the sibling note further down this file records 127 for this same
            #: `-c` instrumentation, so name the form wherever the code is quoted), so a row for
            #: it would grade a spelling the pin is allowed to refuse. It is kept because it is
            #: the rule the opener relies on (a pattern substitution takes back exactly one
            #: level), and the alternative — a counter that only ever increments — is the shape
            #: that made `_pat_sub` unreachable. Revisit if a `bash -n`-clean discriminator is
            #: ever found; this file forbids keeping a mechanism no assertion can falsify, so
            #: the exception is stated here rather than left silent.
            _pat_sub = 0
            while k < n and _depth:
                c = line[k]
                if c == "\\":
                    k += 2
                    _cmd = False
                    continue
                if c in "'\"":
                    m = k + 1
                    while m < n:
                        if line[m] == "\\" and c == '"':
                            m += 2
                            continue
                        if line[m] == c:
                            break
                        m += 1
                    if m >= n:
                        return None
                    k = m + 1
                    _cmd = False
                    continue
                if line.startswith("${", k):
                    # The content of a nested expansion is not code either, and a `)` in it
                    # is a literal: skip the whole thing the same way the outer walk does.
                    _inner = _parameter_expansion_end(line, k)
                    if _inner is None:
                        return None
                    k = _inner
                    _cmd = False
                    continue
                if c.isalpha() or c == "_":
                    _w = k
                    while _w < n and (line[_w].isalnum() or line[_w] == "_"):
                        _w += 1
                    _word = line[k:_w]
                    _opened = False
                    if _word == "case" and _cmd:
                        if _pat_sub:
                            # ⛔ REFUSED, NOT GUESSED, AND NOT BLANKED (#15098 review round
                            # 12, P2 — MEASURED). A `case` opened inside a `$( … )` that is
                            # ITSELF in case-pattern position cannot be modelled: `_pat_sub`
                            # is a COUNT, so the walk cannot say which frame the next `)`
                            # belongs to. Certifying an extent here is the fail-OPEN direction:
                            # `  : ${x:-$(case q in $(case r in z) : ;; esac)) echo } ;; esac)
                            # ; fi ; }` is `bash -n` rc 0 (len 72) and came back 54, leaving
                            # `;; esac) ; fi ; }` READABLE AS CODE — a synthesised `fi` closer.
                            # The caller treats `None` as UNREADABLE, so this fails closed, just
                            # as the two already-graded shapes in
                            # `test_the_unmodelled_nested_case_in_a_pattern_substitution_refuses`
                            # do; the class is unreachable in this repo's artifact (measured: no
                            # `${…$(case …)}` construct in `.github/scripts/`).
                            return None
                        _cases.append("await_in")
                        _opened = True
                    elif _word == "in" and _cases and _cases[-1] == "await_in":
                        _cases[-1] = "pattern"
                        _first = True
                        _opened = True
                    elif _word == "esac" and _cases and (
                            (_cases[-1] == "body" and _cmd)
                            or (_cases[-1] == "pattern" and _first)):
                        # only where a pattern LIST would start does `esac` close the case;
                        # `a|esac)` is a literal alternative and `(esac)` a literal group.
                        # A body is terminated by `esac` directly too (`case x in a) :; esac`
                        # is `bash -n` rc 0 — measured), so `body` closes here as well.
                        # ⛔ AND ONLY IN COMMAND POSITION: bash terminates a case from a body
                        # only where `esac` starts a command, and this file states the same
                        # rule for `fi` above. Without the `_cmd` half, an `esac` used as an
                        # ARGUMENT closed the frame — on `  : ${x:-$(case x in a) echo esac
                        # ;; b) echo y } ;; esac) ; fi ; }` (`bash -n -c` rc 0) that measured
                        # extent **48 against len 66**, left ` ;; esac) ; fi ; }` READABLE AS
                        # CODE, and `_arm_line_tokens` minted a `close` at 60: a SYNTHESISED
                        # `fi` CLOSER bash does not have, i.e. the #2140 false-GREEN
                        # direction. Gated, it measures 66 == len and mints no token (#15098
                        # review round 7, P2 — MEASURED).
                        # ⛔ THE `body` ARM'S EXISTENCE IS ITSELF UNFALSIFIABLE, DECLARED
                        # HERE RATHER THAN LEFT SILENT (this file's own rule, and the same
                        # exception `_pat_sub` carries below): deleting the arm outright
                        # leaves the suite GREEN, because every bash-clean shape tried
                        # reaches the enclosing `)` with or without it — re-run the suite at
                        # the head you read with the arm removed and confirm it is green
                        # before trusting this sentence (⛔ NO PASSED-COUNT IS TYPED HERE:
                        # this comment carried **183**, which was true at `15fef71a1ec2` and
                        # stale by two rows three commits later, #15098 review round 8, P2).
                        # What IS graded is the `_cmd` gate —
                        # `test_esac_as_an_argument_never_closes_the_case`
                        # reds when it is dropped. The arm is kept because it states the rule
                        # bash follows (`; esac` closes a body); revisit if a bash-clean
                        # discriminator for its presence is ever found.
                        # ⛔ AND NEVER IN `await_in`, WHERE THE WORD IS THE CASE HEAD: the
                        # condition this replaces was `_cases[-1] != "pattern" or _first`,
                        # which `await_in` SATISFIES — so `$(case esac in x|esac) … )`
                        # popped the frame before `in` was ever read, `_first` stayed False
                        # for the pattern list, and the pattern's own `)` was taken as the
                        # SUBSTITUTION's closer: extent **43 against bash's 53** on
                        # `  : ${x:-$(case esac in x|esac) echo BODY } ;; esac)}`, leaving
                        # `;; esac)}` READABLE AS CODE — the fail-OPEN direction this walk
                        # exists to refuse, and no row covered it (#15098 review round 6,
                        # P1 — MEASURED; the same line with `zz` as the case word was
                        # already correct at 51 == len, so the trigger is the word alone).
                        _cases.pop()
                    if not _opened and _cases and _cases[-1] == "pattern":
                        _first = False          # any other word in a pattern list IS one
                    k = _w
                    # ⛔ A RESERVED WORD THAT OPENS A COMMAND LIST PUTS THE NEXT WORD IN
                    # COMMAND POSITION (#15098 review round 2, P3 — MEASURED):
                    # `$(if :; then case q in x) echo } ;; esac; fi)` is `bash -n` rc 0 and
                    # prints `[]`, but `then` was not read as introducing a command, so the
                    # `case` after it opened nothing and its pattern's `)` was taken as the
                    # substitution's — extent 41 against bash's 55 (under-blanked, so the
                    # tail read as code: the fail-CLOSED direction, but a wrong diagnosis
                    # about a `bash -n`-clean line). The list is the one `_at_command_position`
                    # used before the phase walk replaced it.
                    # ⛔ APPLIED UNCONDITIONALLY ON PURPOSE, AND RECURSING WAS MEASURED AND
                    # REFUSED (#15098 review round 9, P2 — MEASURED). Recursing
                    # (`_cmd and _word in …`, so an ARGUMENT `then` opens nothing) IS
                    # observable and it errs in the FAIL-OPEN direction. On
                    #
                    #     : ${x:-$(for ((i=0;i<1;i++)) do case q in x) echo } ;; esac; done)}
                    #
                    # (`bash -n -c` rc 0, len 69, this walk 69 == len) the recursed form
                    # computes **53**, leaving ` ;; esac; done)}` readable as code, and it
                    # reds `test_a_reserved_word_that_opens_a_list_starts_a_command`.
                    # ⛔ An earlier form of THIS comment claimed the recursion was
                    # unobservable on any `bash -n`-clean shape and cited a shape bash
                    # rejects; both halves were false, and the row that falsifies them was
                    # already in this file. `!` and `{` are read as CHARACTERS below, which
                    # is where they belong.
                    _cmd = _word in ("if", "then", "else", "elif", "do", "while",
                                     "until", "time", "coproc", "!")
                    continue
                if _cases and _cases[-1] == "pattern" and line.startswith("$((", k):
                    # ⛔ A `$(( … ))` IN A PATTERN IS A REAL SUBSTITUTION, NOT A LITERAL
                    # GROUP (#15098 review round 4 / #15067 review round 40, P1/B —
                    # MEASURED). bash: `: ${x:-$(case q in $(x)) echo } ;; esac)}` is
                    # `bash -n` rc 0 and ends at the LAST `}` — the line's final character; a
                    # flat pattern count ended at the `)` of `$(x)` and computed 35, leaving
                    # `;; esac)}` unblanked. The direction is truncation (fail-closed), but the
                    # diagnosis about the artifact is wrong.
                    _depth += 2
                    _pat_sub += 2
                    k += 3
                    continue
                if _cases and _cases[-1] == "pattern" and line.startswith("$(", k):
                    _depth += 1
                    _pat_sub += 1
                    # A substitution STARTS at command position (#15098 review round 12).
                    # Without this the word after `$(` is never read as a reserved word, so
                    # the `case` frame that makes this class unmodellable never opens and the
                    # refusal above is unreachable.
                    _cmd = True
                    k += 2
                    continue
                if c == "(":
                    # ⛔ THE PATTERN-GROUP RULE MUST NOT APPLY INSIDE A PATTERN
                    # SUBSTITUTION (#15098 review round 7, P2 — MEASURED). In
                    # `$(((1+2)))` inside pattern position the INNER `(` belongs to the
                    # arithmetic, not to a literal `(pattern)` group: swallowing it as one
                    # left the counters a level closer than bash's, so the inner `)` was
                    # taken back by `_pat_sub` and the expansion's own `)` terminated the
                    # pattern list early. Extent came back SHORTER than bash's on a
                    # `bash -n`-clean line — a wrong diagnosis about a shape this file's
                    # own doctrine says must be read as code. MEASURED on
                    # `  : ${x:-$(case q in $(((1+2)))) echo } ;; esac)}` (len 49,
                    # `bash -n -c` rc 0): 49 == len WITH this guard, 39 without it — the
                    # guard is what the row `test_an_arithmetic_pattern_inside_a_case_keeps
                    # _the_extent` grades, and removing it reds THAT row and nothing else —
                    # measured at this head: `1 failed, 184 passed`. ⛔ It read "**2 failed**"
                    # until round 13, and that spelling was TRUE when written (round 9:
                    # `2 failed, 183 passed` on `12dda80b`, the arithmetic row plus
                    # `test_the_unmodelled_nested_case_in_a_pattern_substitution_refuses`) —
                    # round 12's explicit `_pat_sub` refusal now catches that row
                    # INDEPENDENTLY of this guard, so it no longer tracks it. The parenthetical
                    # that used to sit here called "that row and nothing else" an under-report;
                    # at this head it is the accurate reading (#15098 review round 13, P2 —
                    # MEASURED: the same mutant on both heads, `2 failed` then, `1 failed` now).
                    # ⛔ DISABLING THE WHOLE GUARD (`if False and …`) is a DIFFERENT mutant and
                    # reads `2 failed` (this row plus `…pattern_group…`) — not the one this
                    # sentence names.
                    # The review that found this measured 14/663 mismatches over a corpus of
                    # `bash -n`-clean `${x:-$(case …)}` lines, every one this spelling.
                    #
                    # ⛔ DECLARED UNMODELLED, AND THE TRADE IS MEASURED (#15098 review round 7,
                    # second pass). This guard fixes 201 shapes in a 1,035-line generated corpus
                    # of `bash -n`-clean lines and REGRESSES 8 — all to `None` (a refusal), none
                    # to an over-long or truncated extent. The regressed shapes nest a `case`
                    # INSIDE the pattern substitution, so a literal `(pattern)` group there is
                    # given a `_depth` level this rule should not give it, and its `)` is taken
                    # back by `_pat_sub` instead of terminating the pattern list. Modelling it
                    # needs per-level case depth (a stack of `len(_cases)` snapshots), not a
                    # scalar; `_pat_sub` is a count and cannot say which case a level belongs to.
                    # The refusal is fail-CLOSED (the caller asserts `_bash_code_text` is not
                    # None), and the shapes are unreachable in this repo's artifact: no
                    # `.github/scripts/` file contains a `${…$(case …)}` construct at all. The
                    # two shapes are graded as refusals by
                    # `test_the_unmodelled_nested_case_in_a_pattern_substitution_refuses`, so this
                    # limit cannot drift silently — the file forbids an ungraded mechanism.
                    if _cases and _cases[-1] == "pattern" and not _pat_sub:
                        _first = False          # a `(pattern)` group opens NOTHING
                    else:
                        _depth += 1             # a real subshell / `$(` opens one
                        if _pat_sub:
                            # ⛔ DECLARED UNOBSERVABLE (#15098 review round 10, P3 —
                            # MEASURED): deleting this half leaves the whole suite green
                            # (`185 passed`), so no row separates it from its mirror, the `)`
                            # closer declared below. `_pat_sub` is a COUNT, not a stack, so the
                            # open half and the close half are ONE accounting: the level a `(`
                            # opens inside a pattern substitution is taken back by the matching
                            # `)`, and this branch states the open. Kept and declared, like the
                            # two sibling halves above, rather than deleted — this same round
                            # learned that a "no divergence" sweep is only as good as its
                            # corpus, and here the deletion was not the thing measured.
                            _pat_sub += 1       # …and one nested inside it takes it back
                        _cmd = True
                    k += 1
                    continue
                if c == ")" and _pat_sub:
                    _pat_sub -= 1
                    _depth -= 1
                    k += 1
                    continue
                if c == ")":
                    if _cases and _cases[-1] == "pattern":
                        _cases[-1] = "body"     # this `)` TERMINATES the pattern list
                        _first = False
                        _cmd = True
                    else:
                        _depth -= 1
                        _cmd = False
                    k += 1
                    continue
                if c in ";&":
                    # `;;` `;&` `;;&` end a case BODY and start the next pattern list — a
                    # PATTERN LIST, so the next token is a pattern and not a command. A
                    # SINGLE `;` is an ordinary separator and must NOT leave the body
                    # (`case q in x) a=$(b; c) ;; esac` would otherwise read the nested
                    # `)` as a pattern terminator).
                    if line.startswith(";;&", k):
                        _term, _sep = True, 3
                    elif line.startswith(";;", k) or line.startswith(";&", k):
                        _term, _sep = True, 2
                    else:
                        _term, _sep = False, 1
                    if _term and _cases and _cases[-1] == "body":
                        _cases[-1] = "pattern"
                        _first = True
                        _cmd = False            # the next token is a PATTERN
                    else:
                        _cmd = True             # an ordinary separator: a command may follow
                    k += _sep
                    continue
                if c == "|":
                    # in a pattern list a `|` separates PATTERNS (`case x in a|b) …`), so
                    # it starts another pattern, never a command (#15098 review round 2)
                    if _cases and _cases[-1] == "pattern":
                        _first = False
                        _cmd = False
                    else:
                        _cmd = True             # `|` and `||` start a command
                    k += 1
                    continue
                if c.isspace():
                    k += 1
                    continue
                if c in "{}!":
                    _cmd = True                 # a brace group or `!` starts a command
                    k += 1
                    continue
                k += 1
                _cmd = False
            if _depth:
                return None
            j = k
            continue
        if ch == "}":
            return j + 1
        j += 1
    return None


def _bash_code_text(line: str) -> str | None:
    r"""`line` with `#` comments and quoted spans blanked out — the text bash TOKENIZES.

    ⛔ A QUOTED WORD IS NOT A RESERVED WORD, AND THIS IS WHAT THE SCAN RELIES ON
    (#15022 review cycle 17, P2 — MEASURED). `echo 'the route if the dark half is stale'`
    sits in the checked-in arm: counting `if` there would open a block that no `fi` closes,
    so the arm would WIDEN over the red reading — the #2140 false PASS this pin exists to
    refuse. Blanks are used, not deletions, so a message can still name the physical line.

    Returning `None` means UNREADABLE, and an unmatched quote is only ONE way to get there
    (#15098 review round 4 / #15067 review round 40, P3 — a `None`-means-unmatched-quote
    docstring was measured FALSE): the rest of the line may be a multi-line string whose
    code and prose cannot be told apart, an expansion `${…}` may never close, or its extent
    may not be segmentable. `_bash_code_text("  : ${x:-$'a\\'b'}")` is `None` and `bash -n`
    is rc 0. The caller's message was corrected for exactly this reason; this sentence is
    the other half of the same claim.
    """
    # ⛔ THE COMMENT CUT COMES FROM `_comment_start`, THE SAME AUTHORITY
    # `_strip_trailing_comment` USES (#15067 review round 41, P0/A — MEASURED). Keeping a
    # local copy of the rule here is what let the two lexers drift: this one cut at a `#`
    # after ANY `)`, deleting an `if`/`fi` that bash tokenizes and hiding text the scan
    # needed. An UNREADABLE line is `None` (the caller raises), which is the direction that
    # cannot manufacture a GREEN.
    # ⛔ NO `mid_word_before` PARAMETER HERE, ON PURPOSE (#15098 review round 5, P3 —
    # MEASURED). The carried word state is a PHYSICAL-line fact, and this function is only
    # ever asked about a JOINED logical line (`_step_logical_lines`/`_step_logical_spans`),
    # where `_comment_start` re-derives it in the walk. A parameter that no caller ever
    # passes is the "mechanism no assertion can falsify" this file deletes elsewhere, so it
    # was dropped rather than kept as a wish. ⛔ AND THE "JOINED LOGICAL LINE ONLY" HALF WAS
    # MEASURABLY FALSE (#15067 review round 45, P3/B — MEASURED): exactly ONE call site is a
    # PHYSICAL line — the unreadable-line message (`_bash_code_text(lines[_i])`), which
    # therefore reports the CHAIN's first line rather than the line that carries the quote.
    # ⛔ NO TOTAL IS TYPED HERE, and this sentence's own history is why: it carried a
    # head-bound literal attributed to no instrument. It said **27**, which was
    # `grep -c '_bash_code_text('` minus two PROSE mentions — measured, the grep is **29**
    # at both `779558c1b644` and `91825b2f4655` (25 `ast.Call` + the `def` line + 3 prose
    # mentions), so the figure named no command a reader could run. The replacement clause
    # then said the sentence had "said 25": it never did (`git log -S'there are 27 call
    # sites'`), and 25 is exactly what the AST measures at that head — so that clause
    # contradicted its own parenthetical (#15098 review round 7, P2 — MEASURED, both
    # directions). Re-derive at the head you read by counting `ast.Call` nodes whose
    # `func.id == "_bash_code_text"` — never from a line-grep and never from this comment,
    # and ⛔ NOT FROM A PRESENT-TENSE TOTAL TYPED HERE EITHER: an earlier form of this
    # clause carried "27 once this round's two rows land", and by the time the round was
    # three commits long the same head measured higher still (#15098 review round 8, P2).
    # The count moves with every row that adds a call, which is exactly why no current
    # figure is typed; the ONE-physical-line claim is the part that matters and it is what
    # the diagnosis rests on.
    # Diagnosis only (the caller still raises), so it
    # is recorded here instead of fixed: passing a state there would name the right line.
    _readable, _cut = _comment_start(line)
    if not _readable:
        return None
    if _cut is not None:
        line = line[:_cut]
    out: list[str] = []
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch == "\\":                      # outside quotes an escape hides one character
            out.append("  " if i + 1 < n else " ")
            i += 2
            continue
        if ch == "$" and line.startswith("${", i):
            # ⛔ `${…}` IS PARAMETER EXPANSION, AND ITS CONTENT IS A NAME AND A PATTERN, NOT
            # CODE (#15067 review round 37, P1/A — MEASURED, end-to-end). `${x%;fi;}` and
            # `${x%;if }` are PATTERNS: bash tokenizes neither `if` nor `fi` there, but this
            # function passed them through, so the arm's depth was counted from them — a `+1`
            # on an arm one-liner (`if true; then :; fi; : ${drift_title%;if }` -> net +1
            # against bash's 0) and a `-1` on the red arm (`: ${drift_title%;fi;}`). The arm
            # then ran onto the RED arm: `outside == []` GREEN, `bash -n` rc 0, the RC=1 run's
            # stub receiving `resolve --title t --why w`, and the whole suite `163 passed`.
            # ⛔ AND THE EXTENT MUST BE BASH'S EXTENT (#15067 review round 38, P1/A — MEASURED).
            # A brace counter that nests on every `{` blanked a closer bash HONOURS
            # (`${x:-a{b}; fi; : }` — bash ends the expansion at the FIRST unmatched `}`, so
            # `fi` closes a block) and one that ends at a `}` inside `$(…)` synthesised a
            # closer bash never tokenizes (`${x:-$(echo }); fi; : }`). Both were demonstrated
            # end-to-end with a stub receiving `resolve` and `164 passed`. The extent is now
            # computed by `_parameter_expansion_end`, which follows the shapes bash's own
            # parser honours (quotes, escapes, `$(…)` with `case`, nested `${…}`, backticks).
            # ⛔ AND THAT IS A NARROWER CLAIM THAN "NEVER WRONG", on purpose (#15067 review
            # round 39, P2/B — a wider claim here WAS measurably false): a shape this does not
            # model can still yield an extent that is not bash's — in EITHER direction — and an
            # OVER-long extent is not fail-closed, because it can swallow the guard's `else`.
            # That is exactly what a bare `(` did (round 39, P0/A). What it refuses — an
            # expansion it cannot segment — is a genuine fail-closed `None`.
            _exp_end = _parameter_expansion_end(line, i)
            if _exp_end is None:
                return None                 # unreadable: the expansion never closes
            out.append(" " * (_exp_end - i))
            i = _exp_end
            continue
        if ch in "'\"":
            # `$'…'` is ANSI-C quoting: a backslash escapes INSIDE it, so `$'it\'s'` is one
            # span. `$` does not change where the span ENDS for `'` in any other case, and
            # for `"` no escape handling is needed beyond the one bash applies.
            ansi = ch == "'" and i > 0 and line[i - 1] == "$"
            j = i + 1
            while j < n:
                if line[j] == "\\" and (ansi or ch == '"'):
                    j += 2
                    continue
                if line[j] == ch:
                    break
                j += 1
            if j >= n:
                return None
            out.append(" " * (j - i + 1))
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


#: The two token kinds a physical line contributes to the arm's `if`/`fi` DEPTH.
_ARM_OPEN, _ARM_CLOSE = "open", "close"


def _arm_line_tokens(code: str) -> list[tuple[int, str]]:
    """The `if`/`fi` tokens this (blanked) line contributes, IN SOURCE ORDER.

    ⛔ ONE IMPLEMENTATION, BOTH READERS (#15067 review findings 1-2, P2 — MEASURED).
    `_green_arm_line_span` and `_guard_else_start` walk the SAME block and must agree about
    it; the file's own doctrine says why in one sentence — *"One grammar, or the two readers
    disagree and the disagreement is silent"* (`_guard_else_start`). Round 31 taught the span
    reader to count a readable closer wherever it stands and left the else walk on the old
    `_opens_line`/bare-`fi` rule, so the walk's depth became an INFLATION of the span
    reader's: `if true; then :` + `echo x; fi` inside the arm left the walk at depth 2, the
    guard's own `else` was never located, and the RED branch was classified INSIDE —
    `outside == []`, GREEN. MEASURED on the checked-in step with those two lines inserted:
    pre-fix `inside=[200, 201, 202, 205] outside=[]`; post-fix the guard's branch is OUTSIDE.

    ORDER MATTERS, which is why this returns positions and not two counts (#15067 review
    finding 2, P2 — MEASURED). A line that CLOSES the guard and OPENS a block
    (`fi; if [ -n "${V:-}" ]; then`) has one of each, so a net count reads it as neutral and
    the arm spans on to the NEXT readable `fi` — one block late, over whatever the red arm
    holds. In source order the closer comes first and ends the arm right there, which is
    what bash does and what the pre-round-31 `fi`-line rule did by other means.
    """
    tokens: list[tuple[int, str]] = []
    for _m in _IF_OPENER_RE.finditer(code):
        if _if_opens(code, _m):
            tokens.append((_m.start(), _ARM_OPEN))
    for _m in re.finditer(r"\bfi\b", code):
        if _fi_closes(code, _m):
            tokens.append((_m.start(), _ARM_CLOSE))
    tokens.sort()
    return tokens


def _arm_depth_through(code: str, depth: int) -> tuple[int, bool]:
    """Apply one line's tokens to `depth` IN SOURCE ORDER; say whether the arm CLOSED.

    `depth` counts the guard's OWN `if`, so both callers start a walk at 1 and the arm
    closes when a closer takes the depth to 0 — at the token that closes the guard,
    whatever else the same line does after it. A balanced one-liner
    (`if true; then :; fi`, `if … & fi`) runs 1 -> 2 -> 1 and is neutral, exactly as bash
    treats it.
    """
    closed = False
    for _pos, _kind in _arm_line_tokens(code):
        depth += 1 if _kind == _ARM_OPEN else -1
        if depth <= 0:
            closed = True
            break
    return depth, closed


def _green_arm_line_span(lines: list[str]) -> tuple[int, int]:
    r"""The [guard, closing `fi`] LINE indices of the step's `RC == 0` green arm.

    ⛔ DERIVED, NEVER A CONSTANT (#14969 review cycle 2, P3). The arm ends at the `fi` that
    closes the guard's own `if`, found by `if`/`fi` DEPTH — so the arm survives the guard
    line, the `fi` line, the body, or the whole arm being re-indented, and no edit bash
    cannot observe can move it (#15022 review cycle 12, P1). A shape this cannot read raises
    an ASSERTION naming what it measured, never a bare `StopIteration`. The previous
    indentation-derived rule is the defect this replaces: it silently widened over the red
    reading on a dead re-indent of the guard line alone.

    ⛔ THE GRAMMAR IS THE ONE STATED HERE — NOT "KEYWORDS ANYWHERE", NOT ALL OF BASH
    (#15022 review cycle 17, P2 — MEASURED). The previous docstring claimed keywords were
    counted "anywhere on a line (after blanking `#` comments and quoted strings)" while the
    code counted an OPENER only at line start and blanked nothing. Measured on a shape
    `bash -n` accepts (`x = 1 && if …; then …` plus its own `fi`, inserted in the arm): the
    derived span collapsed `(48,202)` → `(48,50)`, the real calls at 198-200 fell OUTSIDE
    it, and the pin reddened with "NO ledger-resolve entry point sits inside the green arm"
    — a diagnosis FALSE about that artifact. What is true is:

    * `#` comments and quoted spans are blanked (`_bash_code_text`), so prose cannot open a
      block; an UNMATCHED quote makes the line unreadable and raises.
    * An OPENER is an `if` reserved word, unquoted, at any column; `if)` is a `case`
      pattern and is not one.
    * A CLOSER is a `fi` reserved word whose statement ends there (`fi`, `fi; …`). A pure
      closer line ends the arm at its own depth; a line that BEGINS with an opener is
      balanced by the closers on it, so bash's one-line `if …; then …; fi` (and the `& fi`
      spelling) is neutral.
    * A line that carries an opener NOT at its start and does NOT balance it is REFUSED,
      loudly. Counting it would make the arm's WIDTH depend on the quoted-string blanking
      above — a hole there WIDENS the arm, and a widened arm is the false PASS. Refusing is
      the fail-closed direction and the message says exactly that, instead of deriving a
      span that is wrong about the artifact.
    """
    starts = [i for i, ln in enumerate(lines) if _is_green_arm_guard(ln)]
    assert len(starts) == 1, (
        f"expected exactly ONE `{_GREEN_ARM_GUARD}` guard in the step, found "
        f"{len(starts)} at {starts!r} — with the green arm's gate unrecognisable nothing "
        "resting on it can say what it protects")
    start = starts[0]
    # ⛔ THE ARM ENDS BY `if`/`fi` DEPTH, NOT BY INDENTATION (#15022 review cycle 12, P1 —
    # MEASURED). An indent rule cannot be right in either direction: matching the `fi` at the
    # guard's OWN indent let a guard-line-only re-indent (+2, cosmetic in bash) resolve to a
    # NESTED `fi` ~100 lines early or to an UNRELATED one later — either way the derived arm
    # is wrong, and a live `resolve_ledger` in the red arm can then be counted INSIDE it,
    # certifying GREEN on the #2140 hazard this pin exists to refuse. Matching `<=` truncated
    # the arm at a nested `fi` instead. Depth is the property bash uses, so it is the property
    # read here: the arm ends at the `fi` that closes the guard's own `if`, whatever the
    # indentation of either line. Only `if`/`fi` are counted (a nested `case`/`for` block does
    # not close an `if`), at line start and outside comments — the only shape this step uses.
    # ⛔ KEYWORDS ARE COUNTED PER LINE, NOT PER LINE-START (#15022 review cycle 13, P1 —
    # MEASURED). Counting `if`/`fi` only when they BEGIN a line cannot read bash's ordinary
    # one-line form: `if [ -n "${VERDICT:-}" ]; then echo tick; fi` inside the arm increments
    # the depth and never decrements it — the `fi` is mid-line — so `end` stayed None and TWO
    # pins red with "the green arm's … has no closing `fi` at its own nesting depth". MEASURED
    # on that insertion, with `bash -n` on the extracted step returning 0, and the pre-fix
    # INDENT rule read the arm as unmoved: a false BLOCK, and a REGRESSION this diff
    # introduced (origin/main tolerated the edit). The offset that a dangling `if` leaves is
    # also what would WIDEN the arm over the red reading in another artifact, which is the
    # #2140 false PASS the depth rule exists to prevent — so the counting has to be exact in
    # both directions, not merely loud. A `#` comment is stripped first: a commented `fi`
    # closes nothing.
    depth = 1                       # the guard's OWN `if`; see `_arm_depth_through`
    end = None
    # ⛔ LOGICAL LINES, NOT PHYSICAL ONES (#15067 review round 34, P1/A — MEASURED). See
    # `_step_logical_spans`: bash deletes the `\`+newline pair before tokenizing, so a
    # keyword SPLIT across a continuation (`els\` + `e`, `f\` + `i`, `i\` + `f`) is the
    # real keyword and neither fragment alone is. Walking physical lines made all three
    # invisible.
    for _first, _last, _joined, _segs in _step_logical_spans(lines):
        if _last < start + 1:
            continue
        j = _first
        code = _bash_code_text(_joined)
        if code is None:
            # ⛔ NAME THE PHYSICAL LINE THAT CARRIES THE QUOTE, NOT THE CHAIN'S FIRST LINE
            # (#15067 review round 35, P3/B — MEASURED). A joined logical line reports its
            # FIRST physical index, so the old message named (and quoted) a line with no
            # unmatched quote: inserting `["  echo ok \\", "  echo 'oops", "  echo closed'"]`
            # raised "line 203 carries an UNMATCHED QUOTE ('echo ok \\')" about line 202.
            j = next((_i for _i in range(_first, _last + 1)
                      if _bash_code_text(lines[_i]) is None), _first)
        assert code is not None, (
            f"the green arm's line {j + 1} cannot be read as code "
            f"({lines[j].strip()!r}) — either an UNMATCHED QUOTE (this scan blanks quoted "
            "spans before it reads a keyword, and it cannot tell where a string that "
            "continues past the newline ends) or a `${…}`/`$(…)` extent it does not model "
            "(#15067 review round 40, P2/B — naming only the quote made this a diagnosis "
            "measurably FALSE about a `bash -n`-clean line with balanced quotes). The arm's "
            "extent is unreadable, so no verdict resting on it is evidence. Close the quote "
            "on its own line (or spell the string without one), or spell the expansion in a "
            "shape `_parameter_expansion_end` models")
        stripped = code.strip()
        if not stripped:
            continue
        # ⛔ THE GRAMMAR THIS SCAN READS IS THE GRAMMAR STATED HERE, AND IT IS NOT ALL OF
        # BASH (#15022 review cycle 15, P3 — MEASURED, `bash -c` as the primary source).
        # A one-line `if … ; fi` and `if … & fi` both open AND close on one physical line,
        # so each is neutral; counting the `if` without the `fi` made the arm unreadable.
        # The separator set is `;` and `&` because BOTH are legal (`bash -c 'if true;
        # then echo y & fi'` prints `y`, rc 0): a `;`-only test raised "has no closing
        # `fi`" on the `&` shape — a diagnosis measurably FALSE about that artifact, and
        # a regression against the pre-cycle-14 word-level test it replaced.
        #
        # A `case` PATTERN is not the keyword: `fi )`, `fi|other)` and `if)` are patterns,
        # so a `fi` counts only when what follows it is the end of the statement, and an
        # OPENER must be `if` followed by whitespace or end-of-line. Anything else
        # (`fi && true`, `fi 2>/dev/null` — both legal closers in bash) is NOT read: the
        # scan raises the named assertion below rather than spanning wrongly. That is the
        # fail-closed direction and it is graded by row (h1d), not asserted in this comment.
        # ⛔ ONLY OPENERS IN COMMAND POSITION COUNT (#15023 review round 27, P1/A —
        # MEASURED): an argument `if` inflates the depth and widens the arm over the red
        # reading. See `_if_opens`.
        _tokens = _arm_line_tokens(code)
        _opens = sum(1 for _p, _k in _tokens if _k == _ARM_OPEN)
        _closers = len(_tokens) - _opens
        _opens_line = re.match(r"if(?=\s|$)", stripped) is not None
        # ⛔ A MID-LINE OPENER IS REFUSED, NOT COUNTED (#15022 review cycle 17, P2 —
        # MEASURED). `x=1 && if …; then …` opens a REAL block and bash runs it — but
        # attributing it needs the quoted-string blanking to be perfect for the arm's
        # WIDTH, and a hole there widens the arm over the red reading (the #2140 false
        # PASS). A span that is silently three lines long is worse than a refusal whose
        # message is true, so this raises — and says what it cannot read.
        if _opens and not _opens_line and _opens > _closers:
            # …and the same physical attribution for the opener refusal
            _open_pos = next(_p for _p, _k in _tokens if _k == _ARM_OPEN)
            j = _phys_of(_segs, _open_pos)
            raise AssertionError(
                f"the green arm's line {j + 1} carries a MID-LINE `if` BLOCK OPENER "
                f"({stripped!r}) that this scan cannot attribute: an `if` here opens a "
                "block that continues past the line, and counting it would make the "
                "derived arm's WIDTH depend on quoted-string blanking — a hole there "
                "WIDENS the arm over the red reading, so the shape is refused loudly "
                "instead of derived. The arm's extent is unreadable, so no verdict "
                "resting on it is evidence. Put the opener at the start of its own line")
        # ⛔ A CLOSER IS COUNTED WHEREVER IT STANDS ON THE LINE, NOT ONLY WHEN THE LINE
        # STARTS WITH `if` OR IS *EXACTLY* `fi; …` (#15067 review round 31, P0/A — MEASURED).
        # The previous shape applied `_closers` ONLY inside the `_opens_line` branch, so a `fi`
        # on any other line contributed NOTHING even after `_fi_closes` had accepted it — while
        # bash closes the block right there. Net arm depth then ran +1 against bash, the
        # guard's real `fi` was consumed as an inner closer, and the derived end landed on the
        # NEXT depth-0 `fi`, which can sit on the RED arm. Three measured spellings, `bash -n`
        # rc 0 in each: `: ; fi`, `done < "$errf" || true; fi` (a pure reflow of the shipped
        # step), and `fi && true`. With the arm's end moved onto the red arm and one
        # under-counted opener there (`time if …`), the scan returned `outside == []` — GREEN —
        # while the stub received `resolve --title t --why w` and the whole suite stayed 155
        # passed. So the closer side is now symmetric with the opener side: both are counted on
        # every line, and both predicates keep their own discipline (`_fi_closes` refuses an
        # argument `fi` and an unattributable tail; `_if_opens` refuses an argument `if`).
        # ⛔ AND THEY ARE APPLIED IN SOURCE ORDER, NOT AS A NET COUNT (#15067 review finding
        # 2, P2 — MEASURED). A net count reads `fi; if [ -n "${V:-}" ]; then` — the guard's
        # real closer SHARING ITS LINE with a new opener — as neutral (`+1 -1`), so the arm
        # spanned on to the NEXT readable `fi`, one whole block past the guard and over
        # whatever the red arm holds. MEASURED on the checked-in step: that line inserted at
        # the arm's end moved the derived end from line 203 to line 205. `_arm_depth_through`
        # ends the arm AT the token that closes the guard, which is both what bash does and
        # what the pre-round-31 `fi`-line rule got by other means.
        if _tokens:
            _before = depth
            depth, _closed = _arm_depth_through(code, depth)
            if _closed:
                # …and report the PHYSICAL line the closing token sits on, so the message
                # and the arm's end name a real line even when the token was joined.
                _close_pos = 0
                _walk = _before
                for _pos, _kind in _tokens:
                    _walk += 1 if _kind == _ARM_OPEN else -1
                    if _walk <= 0:
                        _close_pos = _pos
                        break
                end = _phys_of(_segs, _close_pos)
                break
    assert end is not None, (
        f"the green arm's `{_GREEN_ARM_GUARD}` at line {start + 1} has no closing `fi` "
        f"THIS SCAN CAN READ (depth was {depth} at the end of the step, where 1 is the "
        "guard's own unclosed `if`). The line may close "
        "the block in bash and still be unreadable here: this scan reads only `fi`, "
        "optionally followed by `; …`, so a legal closer such as `fi && …` or `fi "
        "2>/dev/null` leaves the depth UNCLOSED and this assertion fires. ⛔ AND THE ROUND-31 "
        "TEXT HERE CLAIMED THE OPPOSITE — that such a closer silently spanned to the next "
        "readable `fi` — WHICH IS FALSE (#15067 review round 32, P2/B — MEASURED): replacing "
        "EACH inner `fi` of the shipped arm with `fi && true`, one at a time, raises this "
        "assertion every time (0-idx 102, 153, 195, 202) — WHEN THE REST OF THE ARTIFACT IS "
        "CODE. ⛔ IT IS NOT A GUARANTEE: a red-arm HERE-DOCUMENT BODY `fi` is a closer the scan "
        "reads and bash never closes, so the same missed closer then lets the walk run into "
        "the red arm and the end lands on that body line (measured: span 206 and 209, GREEN, "
        "the stub receiving `resolve`). Declared open, category A, tracked as #15070")
    return start, end


def _step_logical_lines(lines: list[str]) -> list[tuple[int, str]]:
    r"""Join the step's `\` continuations, keeping each logical line's FIRST index.

    ⛔ THE STEP'S OWN WRAPPING STYLE IS A SPELLING OF THE SAME EDIT (#14969 review cycle 2,
    P3 — MEASURED). The file wraps every long substrate call as
    `bash .github/scripts/auto-file-issue.sh \` + `  resolve …`, so a scan of RAW lines
    cannot see the verb: inserting that wrapped form on the RED arm left all 39 pins green,
    including this one. The index kept is the PHYSICAL line the continuation STARTS on, so a
    failure message still names a real line.
    """
    out: list[tuple[int, str]] = []
    buf, start = "", None
    _state = _COMMENT_STATE0         # the carry across a `\`+newline join
    for i, ln in enumerate(lines):
        if start is None:
            start = i
        # ⛔ BASH DELETES THE BACKSLASH-NEWLINE PAIR; IT DOES NOT INSERT A SPACE
        # (#15022 review cycle 11, P2 — MEASURED). A joiner that substituted " " turned
        # `resolve_\` + `ledger` into `resolve_ ledger` and `res\` + `olve` into
        # `res olve`, so a verb SPLIT ACROSS a continuation — which bash runs as
        # `resolve_ledger` / `resolve` — was invisible and the pin reported GREEN while a
        # live red-arm resolve sat outside the guard. That is a false PASS in the exact
        # direction this file forbids, so the pair is DELETED here, matching the shell.
        # (`printf 'resolve_\\\nledger\n' | bash` runs `resolve_ledger`: measured.)
        # The scan collapses whitespace runs afterwards, so the wrapped style
        # (`… auto-file-issue.sh \` + `  resolve …`) is still read as one separated line.
        # ⛔ A COMMENT ENDS AT THE NEWLINE, SO ITS TRAILING `\` CONTINUES NOTHING
        # (#15022 review cycle 7, P2 — MEASURED). Buffering on that backslash joined the
        # NEXT physical line into the comment, so `# … \` + a live substrate call became
        # ONE logical line starting with `#` — which the comment skip in
        # `_ledger_resolve_scan` then dropped, making a REAL red-arm resolve invisible: a
        # false PASS in the pin that exists to see it. `printf '# c \\\necho LIVE\n' |
        # bash` prints LIVE, which is the whole point.
        # ⛔ ONE JOINER (#15067 review round 36, P1/A — MEASURED). This enumeration kept the
        # old `rstrip().endswith("\\") and not lstrip().startswith("#")` rule after round 35
        # fixed the other two readers, so a trailing `# note \` on an arm line merged the NEXT
        # physical line into an ARM-INTERIOR index: a substrate `resolve` that runs only on the
        # RED reading (after the guard's `fi`, which the green path never reaches because it
        # `exit 0`s above) was enumerated into the arm and certified `outside == []` — GREEN —
        # while the RC=1 run's stub received `resolve --title t --why w` and the suite passed.
        _piece, _cont2, _state = _continuation_piece(ln, _state)
        if _cont2:
            buf += _piece
            continue
        # ⛔ A PLAIN NEWLINE ENDS THE WORD (#15098 review round 5 / #15067 review round 42,
        # P0/A — MEASURED, end-to-end). Only `\`+newline is deleted before tokenizing; a bare
        # newline is a SEPARATOR. Re-threading `_mid` on every line made
        # `# reporting the red arm \` at column 0 continue a word that had ENDED, so the
        # comment was kept as code, the next line's `resolve` was read as arm code, and the
        # red arm was certified GREEN: `outside == []`, the RC=1 stub receiving
        # `resolve --title t --why REDARM`, the whole suite `177 passed`.
        # ⛔ THE SAME LEAK WITH THE PREVIOUS LINE ENDING IN A WORD: `fi` / `# note \` / a
        # `resolve` gave `outside == []` at `27991a2b` while the base reports
        # `[(204, '… resolve …')]`, and `_step_logical_lines` joined the two lines where the
        # base keeps them apart — the `# … \` false PASS round 7 closed, re-opened by the
        # carried state.
        _state = _COMMENT_STATE0
        out.append((start, buf + _piece))
        buf, start = "", None
    if start is not None:
        out.append((start, buf))
    return out


#: The carry across a `\`+newline join: bash's word bit, the OPEN `(` kinds (a `)` that
#: closes `$( … )` continues the word, and one opened on the PREVIOUS piece still counts),
#: and the last character (a `(` at index 0 of the next piece still needs its predecessor).
_COMMENT_STATE0 = (False, (), "")


def _comment_scan(
    ln: str,
    state: tuple[bool, tuple[str, ...], str] = _COMMENT_STATE0,
) -> tuple[bool, int | None, tuple[bool, tuple[str, ...], str]]:
    """`(readable, comment index, state after)` — the walk, with bash's carry as a VALUE."""
    #
    # ⛔ THE COMMENT RULE IS A WORD-START RULE, AND TWO SEPARATE MODELS OF IT DRIFTED (#15098
    # review round 4 / #15067 review round 40, P0/A — MEASURED, end-to-end). Measured with
    # `bash -c` as the oracle:
    #
    # (echo hi)# x; echo AFTER          -> prints `hi` only: `#` IS a comment
    # $(true)#note ; echo AFTER         -> `#note: command not found`, then AFTER
    # echo $((1 << 2))#c ; echo AFTER   -> prints `4#c`: `#` is mid-word
    # f() { :; }#c ; echo AFTER         -> rc 2, `unexpected end of file`: `}#c` is ONE
    # word, so the `}` is not the reserved word and
    # the body never closes — NOTHING runs. (#15098
    # review round 5, P3 — the earlier "then the `;`
    # runs AFTER" was MEASURED false.)
    #
    # A `)` that closes `$( … )`/`$(( … ))` CONTINUES the word; a `)` that closes a BARE
    # subshell is an operator. Treating every `)` as a boundary cut the rest of the line —
    # on the enumeration path, before `_bash_code_text` — so
    # `: $(true)#note ; bash …/auto-file-issue.sh resolve --title t --why REDARM` reached
    # `_ledger_resolve_scan` with the resolve GONE (`outside == []` GREEN, the RC=1 run's stub
    # receiving it, the whole suite `171 passed`).
    #
    # ⛔ AND THE WALK IS LINE-LOCAL, WHICH IS ONLY SOUND BECAUSE THE CALLER THREADS THE WORD
    # STATE ACROSS A CONTINUATION (#15098 review round 4, P0/A — MEASURED). Bash deletes
    # `\`+newline BEFORE tokenizing, so `: a\` + `#b ; echo MARK` prints `MARK` — the `#` is
    # mid-word, not a comment. Stripping each physical piece independently cut `#b …` away and
    # reported the red arm GREEN. `mid_word_before` is that carried state.
    #
    # ⛔ AN UNCLOSED `$( … )` CONTINUES TO THE NEXT LINE IN BASH, AND THESE READERS ARE
    # PER-PHYSICAL-LINE — #15070'S REGION-AWARENESS CLASS, DECLARED (#15067 review round 45,
    # P0/A — MEASURED, end-to-end). `: $(` + `)#tag ; … resolve …` is `bash -n` rc 0 with the
    # `#` INSIDE the substitution's word, while a line beginning `)` has no `(` on it: the
    # stack is empty, the `)` is read as a bare subshell's, and the rest of the line is cut.
    # That mutant reads GREEN (`outside == []`) with the RC=1 substrate resolving and the
    # whole suite green. The state DOES cross a `\`+newline join, which is why the same shape
    # written `: $(echo \` + `)#tag` is RED — but an IMPLICIT continuation (no backslash) is
    # the #15070 hole, not this one, and closing it needs region awareness in the span reader
    # rather than another carry bit.
    #
    # ⛔ A `case` INSIDE A SUBSTITUTION IS REFUSED, NOT GUESSED (#15098 review round 4, P0/A —
    # MEASURED). `$(case q in x) echo ;; esac)#tag ; echo MARK` prints `MARK` (the `#` is
    # mid-word), because the `)` at `x)` terminates a PATTERN and not the substitution. A
    # brace/paren counter cannot see that, and a counter's error here is a FALSE PASS in the
    # measured direction. `_parameter_expansion_end` models those phases for the EXTENT
    # question; rather than keep two phase machines that can drift, this returns
    # `(False, None, …)` — UNREADABLE — for a substitution containing `case`, and the callers
    # fail closed (the arm reader raises, the enumeration keeps the whole line). The
    # checked-in step has no `case` inside `$( … )` (measured), so this costs it nothing.
    mid, _stack_in, _prev_carry = state
    i, n = 0, len(ln)
    stack: list[str] = list(_stack_in)   # open `(` kinds, innermost last: "bare" | "dollar"
    while i < n:
        ch = ln[i]
        if ch == "\\":                  # an escape is part of the word
            i += 2
            mid = True
            continue
        if ch == "$" and ln.startswith("${", i):
            _end = _parameter_expansion_end(ln, i)
            if _end is None:
                return False, None, (True, tuple(stack), ln[-1] if ln else _prev_carry)
            i = _end
            mid = True
            continue
        if ch == "$" and ln.startswith("$((", i):
            stack.extend(["dollar", "dollar"])
            i += 3
            mid = False
            continue
        if ch == "$" and ln.startswith("$(", i):
            stack.append("dollar")
            i += 2
            mid = False
            continue
        if ch == "`":
            j = i + 1
            while j < n:
                if ln[j] == "\\":
                    j += 2
                    continue
                if ln[j] == "`":
                    break
                j += 1
            if j >= n:
                return False, None, (True, tuple(stack), ln[-1] if ln else _prev_carry)
            i = j + 1
            mid = True
            continue
        if ch in "'\"":
            _ansi = ch == "'" and i > 0 and ln[i - 1] == "$"
            j = i + 1
            while j < n:
                if ln[j] == "\\" and (_ansi or ch == '"'):
                    j += 2
                    continue
                if ln[j] == ch:
                    break
                j += 1
            if j >= n:
                return False, None, (True, tuple(stack), ln[-1] if ln else _prev_carry)
            i = j + 1
            mid = True
            continue
        if ch == "#" and not mid:
            return True, i, (mid, tuple(stack), ln[i - 1] if i else _prev_carry)
        if ch == "(":
            # ⛔ `)` CONTINUES THE WORD FOR A PROCESS SUBSTITUTION AND AN ARRAY ASSIGNMENT
            # TOO (#15098 review round 5 / #15067 review round 42, P0/A — MEASURED,
            # end-to-end). Only `$( … )` was taught to continue the word, so a `#` after
            # `<( … )` or `arr=( … )` was cut although bash glues it to the word: measured
            # `bash -c 'cat <(true)# ; echo HIT'` -> `cat: /dev/fd/63#: No such file or
            # directory` + `HIT`, and `bash -c 'arr=(a b)# ; echo HIT'` -> `HIT`. Three
            # red-arm mutants of that shape each gave `outside == []` GREEN, the RC=1 stub
            # receiving `resolve --title t --why REDARM`, and the whole suite `177 passed`.
            _prev = ln[i - 1] if i else ""
            # ⛔ `=` IS THE TEST — NOT `=` AFTER A NAME (#15067 review round 43, P0/A —
            # MEASURED, end-to-end). Requiring a name character before the `=` (or `]`/`}`)
            # missed the APPEND compound assignment, whose `=` is preceded by `+`:
            # `arr+=(a)#`, `arr[0]+=(a)#`, `arr[$k]+=(a)#`, `arr[${k}]+=(a)#`,
            # `declare -A m+=([k]=v)#`, `local -a q+=(a)#`, `readonly -a q+=(a)#` are all
            # WORDS to bash (measured with `bash -n` plus a marker file), and each was CUT as
            # a comment by this scan. Mutants of that shape gave `outside == []` GREEN, the
            # RC=1 run's stub receiving `resolve --title t --why REDARM`, and `179 passed`.
            # No `=(`-preceded form is measured as a boundary, so the name-character test is
            # gone rather than extended (it also removes its unproven `}` member).
            _prev = ln[i - 1] if i else _prev_carry
            _word_open = _prev in ("<", ">", "=")
            stack.append("dollar" if _word_open else "bare")
            i += 1
            mid = False
            continue
        if ch == ")":
            _kind = stack.pop() if stack else "bare"
            i += 1
            mid = _kind == "dollar"     # a substitution's `)` continues the word
            continue
        if stack and stack[-1] == "dollar" and not mid and (ch.isalpha() or ch == "_"):
            j = i
            while j < n and (ln[j].isalnum() or ln[j] == "_"):
                j += 1
            if ln[i:j] == "case":
                return False, None, (True, tuple(stack), ln[-1] if ln else _prev_carry)
            i = j
            mid = True
            continue
        mid = ch not in " \t;&|"     # a separator ends the word, anything else starts it
        i += 1
    return True, None, (mid, tuple(stack), ln[-1] if ln else _prev_carry)


def _comment_start(ln: str, mid_word_before: bool = False) -> tuple[bool, int | None]:
    """`(readable, comment index)` — the 2-tuple form every caller of this rule uses."""
    _readable, _cut, _state = _comment_scan(ln, (mid_word_before, (), ""))
    return _readable, _cut


def _word_state_at_end(
    ln: str,
    state: tuple[bool, tuple[str, ...], str] = _COMMENT_STATE0,
) -> tuple[bool, tuple[str, ...], str]:
    r"""The state bash is in at the END of `ln` — the carry for a `\`+newline join.

    ⛔ THIS IS A VALUE, NOT A CHARACTER (#15067 review round 43, P0/A; round 45, P0/A —
    MEASURED, end-to-end). Reading `body[-1]` said "boundary" for an ESCAPED separator
    (`\ ` is a quoted space, so the word continues) and for a piece ending INSIDE an open
    quote; and re-lexing from an empty state DISCARDED the incoming one, so a piece like a
    bare continuation backslash or a comment piece reset the word. Every one of those spellings hid a red-arm
    `resolve` from the enumeration. The state is (word bit, OPEN `(` KINDS, last character)
    — the LAST TWO are needed because the `)` that continues the word can be on a LATER
    physical line than its `(`:
        : $(echo \       (a `$(` opened and never closed on this piece)
        )#tag ; … resolve …
    bash glues `#tag` to the word, so the `#` is CODE; a line-local walk sees `)` with an
    EMPTY stack, calls it a bare subshell and CUTS. Same for `arr+=\` + `(a b)#` and
    `cat <(true\` + `)#`. Those four spellings each gave `outside == []` GREEN, the RC=1
    run's substrate resolving, and `181 passed`.
    """
    _readable, _cut, _after = _comment_scan(ln, state)
    if not _readable:
        # an open quote / unsegmentable construct: treat as CONTINUING, the direction that
        # keeps text the scan might need
        return (True, _after[1], _after[2])
    if _cut is not None:
        ln = ln[:_cut]
        _readable, _c2, _after = _comment_scan(ln, state)
        if not _readable:
            return (True, _after[1], _after[2])
    # ⛔ AN OPEN `(` DOES **NOT** MEAN A WORD IS IN PROGRESS (#15098 review round 9, P2 —
    # MEASURED against `bash`). This arm used to read `_after[0] or bool(_after[1])`, so a
    # piece ending inside an open `$(` CLAIMED the word continued. What actually has to
    # cross the join is the `(`-KIND STACK — that is `state[1]`, carried either way — and
    # bash puts a BOUNDARY after `: $( `:
    #     `printf ': $( \` + newline + `# c` + newline + `)` + newline + `echo OK` | bash`
    #     -> prints `OK`, and nothing else
    # i.e. the continuation piece's leading `#` is a COMMENT there, not a command. The OR
    # read it as CODE on the enumeration path — the fail-closed direction, but a wrong
    # diagnosis about a `bash -n` rc 0 line — and no row could falsify it while it was
    # welded to the stack carry. Row: `test_a_plain_newline_ends_the_word_a_continuation_
    # does_not` reds when the OR is restored (measured: that row, and nothing else).
    return (_after[0], _after[1], _after[2] if ln else state[2])


def _continuation_piece(
    ln: str,
    state: tuple[bool, tuple[str, ...], str] | bool = False,
) -> tuple[str, bool, tuple[bool, tuple[str, ...], str]]:
    """`(this line's CODE, does it continue, the state after)`.

    `state` accepts a bare bool for readability at simple call sites (it means "a word is in
    progress"), and a full `_comment_scan` state for a JOIN CHAIN — see `_word_state_at_end`.
    """
    if isinstance(state, bool):
        state = (state, (), "")
    #
    # ⛔ BASH'S RULE, MEASURED, AND THE THREE SHAPES THE OLD TEST GOT WRONG (#15067 review
    # round 35, P0/A — `bash -c` as the primary source):
    #
    # printf 'x=1 # note \\<newline>echo NEXT\n' | bash        -> NEXT   (comment ends at
    # the newline: NO join)
    # printf 'echo A # n \\<newline>fi\n'      | bash        -> `fi` is CODE (syntax error)
    # printf 'echo x \\ <newline>echo NEXT2\n' | bash        -> prints `x ` then NEXT2
    # (`\\<space>` escapes the
    # space: NO join)
    # printf 'echo x \\\\<newline>echo NEXT3\n'   | bash        -> prints `x \\` then NEXT3
    # (even run: NO join)
    #
    # The old test was `ln.rstrip().endswith("\\") and not ln.lstrip().startswith("#")`:
    # it only recognised a comment that STARTS the line, so a trailing `# … \` joined the
    # NEXT line into the comment (making the guard's `else` invisible — a measured end-to-end
    # false PASS), and `rstrip()` made `\\<space>` look like a continuation (a measured false
    # BLOCK). So: cut the unquoted `#` comment first, then require an ODD run of backslashes
    # as the last character of what remains.
    code = _strip_trailing_comment(ln, state)
    run = len(code) - len(code.rstrip("\\"))
    if run and run % 2 == 1:
        # ⛔ THE BACKSLASH IS DELETED, SO THE WORD STATE IS THE TEXT BEFORE IT (#15067 review
        # round 42, P3/B — MEASURED). Computing it from `code` itself made `: a \` report
        # mid-word although bash joins to `: a ` — a boundary — and a following column-0
        # comment was then KEPT as code: a measured false BLOCK on a resolved RED arm.
        _body = code[:-1]
        return _body, True, _word_state_at_end(_body, state)
    return code, False, _word_state_at_end(code, state)


def _strip_trailing_comment(
    ln: str,
    state: tuple[bool, tuple[str, ...], str] | bool = False,
    mid_word_before: bool | None = None,
) -> str:
    r"""`ln` with an unquoted `#` comment removed — ONE lexer, via `_comment_start`.

    ⛔ THIS FUNCTION AND `_bash_code_text` MUST AGREE ABOUT WHERE A COMMENT STARTS (#15067
    review round 39, P1/A — MEASURED, end-to-end). They model different questions — this one
    cuts, that one blanks — but they decide "is this `#` a comment" with the SAME rule, so
    the rule lives in `_comment_start` and neither re-spells it. When they drifted, a red-arm
    line lost its substrate call before the scan ever saw it and the red arm read GREEN.

    An UNREADABLE line is returned WHOLE rather than cut: keeping text bash may ignore can
    only add needles (the enumeration then reds, the closed direction), while guessing a cut
    is how the resolve disappeared.
    """
    if mid_word_before is not None:     # readability alias used by rows and single lines
        state = mid_word_before
    if isinstance(state, bool):
        state = (state, (), "")
    _cut = _comment_scan(ln, state)[1]
    if _cut is None:                # no comment, or an UNREADABLE line: keep it whole
        return ln
    return ln[:_cut]


def _step_logical_spans(lines: list[str]) -> list[tuple[int, int, str, list[tuple[int, int, int]]]]:
    """`(first_phys, last_phys, joined_text, segments)` per LOGICAL line.

    ⛔ THE ARM AND ELSE READERS MUST WALK LOGICAL LINES, NOT PHYSICAL ONES (#15067 review
    round 34, P1/A — MEASURED, end-to-end). Bash deletes the `\\`+newline pair BEFORE it
    tokenizes, so `els\\` + `e` on two lines IS the reserved word `else`, and `f\\` + `i` is
    the closer — while `_bash_code_text` sees two fragments that are neither. Measured on the
    checked-in step, `bash -n` rc 0 throughout:

        guard closer spelled `els\\` + `e`, substrate `resolve` in the branch, RC=1 run
            -> the stub received `resolve --title t --why w`
            -> `_green_arm_line_span` (48, 204); `_ledger_resolve_scan` outside == [] GREEN
            -> the whole suite `159 passed` and `test_no_ledger_resolve_is_reachable_from_a_
               red_reading` PASSED

    That is the #2140 hazard reached by a spelling no reader could see. `segments` carries
    `(start_offset, end_offset, phys_index)` per contributed fragment so a token found in the
    joined text maps back to a REAL physical line for the failure message and for the span's
    end, which is what keeps a rejection diagnosable.
    """
    out: list[tuple[int, int, str, list[tuple[int, int, int]]]] = []
    buf, segs, first, last = "", [], None, None
    _state = _COMMENT_STATE0         # the carry across a `\`+newline join
    for i, ln in enumerate(lines):
        if first is None:
            first = i
        last = i
        _code_piece, _cont, _state = _continuation_piece(ln, _state)
        if _cont:
            piece = _code_piece
            segs.append((len(buf), len(buf) + len(piece), i))
            buf += piece
            continue
        _state = _COMMENT_STATE0     # a plain newline is a SEPARATOR: the word ends here
        segs.append((len(buf), len(buf) + len(_code_piece), i))
        out.append((first, last, buf + _code_piece, segs))
        buf, segs, first, last = "", [], None, None
    if first is not None:
        out.append((first, last, buf, segs))
    return out


def _phys_of(segments: list[tuple[int, int, int]], pos: int) -> int:
    """The physical line index a character offset in the joined text came from."""
    for start, end, i in segments:
        if start <= pos < end:
            return i
    return segments[-1][2] if segments else 0


# The spellings of a ledger-resolve entry point. `resolve_ledger` is the helper; the other is
# the substrate CLI. Either the script PATH or the VERB may be quoted, split or expanded, so
# the needle is a PATTERN with optional quote characters inside the verb, not a substring
# (#15022 review cycle 8, P1 — MEASURED: a bare-path/bare-verb substring missed
# `…/auto-file-issue.sh "resolve"` and `res"olve"`, so a live red-arm resolve read GREEN).
#
# ⛔ RESIDUAL, DECLARED RATHER THAN HIDDEN: a verb held in a VARIABLE
# ⛔ THIS WAS THE RESIDUAL AND IT IS NOW CLOSED (#15023) — the sentence above is history, not
# the contract. It used to read "those spellings are #15023's scope", which was true of
# `main` and became a FALSE claim the moment this file's dataflow landed: a verb or path in a
# variable is resolved by `_collect_bindings`/`_expand_bindings`, and the rows in
# `test_the_red_arm_scan_is_graded_on_crafted_inputs` grade it. What is still a residual is
# the NARROWER set listed at `_expand_bindings` (`read -r`, `printf -v`, arrays, `set --`, a
# `for` loop variable, ambient `env:`, parameter-expansion modifiers).
# Everything spelled with literal characters — quoted, split or
# bare, on either side — is covered, and `test_the_red_arm_scan_is_graded_on_crafted_inputs`
# grades that claim.
# ⛔ ONE WORD-LEVEL REWRITER IS EXEMPT FROM THAT SENTENCE: **PATHNAME (GLOB) EXPANSION** of
# the PATH word (#15023 review round 22, P2/A — MEASURED).
# `bash .github/scripts/auto-file-issue.s? resolve --title t` matches NO arm here, because the
# path word is not the literal basename — while bash glob-expands it and the substrate really
# receives `resolve` as `$1` (recording stub `ARGV: [resolve] [--title] [t]`;
# `.github/scripts/` holds `auto-file-issue.sh` and `auto-file-issue.test.sh`, and only the
# former matches `.s?`). `auto-file-issue.[s]h` and `auto-file-issue.?h` are live for the same
# reason. Globbing needs the DIRECTORY's contents — the same scope class as `{a,b}` brace
# expansion, which is declared rather than chased — so it is DECLARED at `_SUBSTRATE_CALL_RE`
# and at `_expand_bindings`, and graded GREEN beside `{resolve,}` in (m2h-declared).
#
# ⛔ THE VERB MUST BE THE NEXT WORD AFTER THE PATH — not "anywhere later on the line"
# (#15022 review cycle 10, P3 — MEASURED). A `.*?resolve` shape over-matches the RED arm's
# own `file` invocation: `bash …/auto-file-issue.sh file --title "resolve the drift" …`
# matched it, so a legitimate title word would have reddened the pin — a NEW false BLOCK of
# exactly the class the comment-skip above closes. Requiring the verb to be the FIRST
# argument keeps every literal spelling and drops the prose match.
# ⛔ THE VERB IS NORMALISED, NOT SPELLED OUT IN A PATTERN (#15022 review cycle 12, P2 —
# MEASURED). A per-letter quote pattern still missed four runtime-equivalent literal
# spellings, each of which bash turns into the verb `resolve` and the substrate accepts:
# `\resolve`, `r\esolve`, `r""eso""lve`, `resolve_"ledger"`. Enumerating spellings is a
# losing game; the token is extracted and stripped of quotes and escapes instead, then
# compared to `resolve`. The verb must still be the FIRST argument after the script path,
# which is what keeps a `file --title "resolve the drift"` prose mention out (row m3).
# ⛔ `[^\s;|&<>()]+`, NOT `\S+` (#15022 review cycle 14, P2 — MEASURED). `\S+` swallowed
# a metacharacter glued to the verb, so `resolve||true`, `resolve>/dev/null`, `resolve|tee …`
# and `resolve&&echo …` captured the token `resolve||true` and read GREEN — where
# `origin/main`'s literal-substring needle RED them on the same artifact. That was a
# REGRESSION against the base commit, and it is not a dataflow class: the fix is the
# character class, so the verb stops where the shell stops it.
#: ⛔ A REDIRECTION BETWEEN THE PATH AND THE VERB IS NOT AN ARGUMENT (#15023 review, P1 —
#: MEASURED at `c5f70841a7c64`). `2>/dev/null` leaves argv unchanged — bash passes the verb
#: as `$1` exactly as it would without it (recording stub: `resolve --title x`) — but the
#: token class excludes `>`/`<`, so the capture took `2` as "the FIRST argument after the
#: script path" and every one of these read GREEN on the real step:
#:
#:     bash …/auto-file-issue.sh 2>/dev/null resolve --title x
#:     bash …/auto-file-issue.sh </dev/null resolve --title x
#:     bash …/auto-file-issue.sh 2>>/tmp/l resolve --title x
#:     v=resolve; bash …/auto-file-issue.sh 2>/dev/null "$v" --title x
#:
#: The mirror shape `resolve>/dev/null` IS graded (row m2c), so the graded half made the
#: ungraded half read as covered — and `2>/dev/null` is the ordinary stderr-suppression
#: idiom, not a constructed obfuscation. Redirections are therefore skipped the way the
#: shell skips them — an optional fd number, an operator, and its target — and only then is
#: the verb taken. `[0-9]*(?:…)` still requires the SAME shell word as before, so "the verb
#: is the FIRST argument after the path" is unchanged (`file --title "resolve the drift"`
#: stays out, row m3).
#: ⛔ TWO OPERATOR SPELLINGS WERE MISSING AND BOTH READ GREEN (#15023 review round 17,
#: P1 — MEASURED on the live head, recording stub: `ARG1=[resolve]` on each):
#:
#:     bash …/auto-file-issue.sh >|/tmp/f  resolve --title t     (noclobber — plain bash)
#:     bash …/auto-file-issue.sh {v}>/tmp/f resolve --title t     (fd alloc by NAME, bash 4.1+)
#:
#: `>|` is the ORDINARY way to say "truncate even under `set -C`". The operator list
#: lacked it, so the alternation matched the bare `>` of `>|`, left the `|` in place, and the
#: verb class then refused it — the whole match FAILED and the verb was invisible. `{v}>` is
#: the same failure one token earlier: `[0-9]*` cannot match `{v}`, so the redirection was not
#: skipped at all and the capture took `{v}` as the verb.
#: Neither is declared anywhere, so both were implied-covered holes rather than residuals.
_REDIRECTION = (r"""(?:(?:[0-9]*|\{[A-Za-z_][A-Za-z0-9_]*\})(?:&>>|&>|<<<|<<|<>|>>|>\||>&|<&|>|<)\s*"""
                r"""(?:&\s*[0-9-]+|\$\([^)]*\)|[^\s;|&<>()]+)\s*)""")
#: ⛔ A REDIRECTION'S TARGET CAN BE A COMMAND SUBSTITUTION, and then it is still a target
#: (#15023 review round 13, P2/A — MEASURED). The first cut's target class `[^\s;|&<>()]+`
#: cannot match `$(mktemp)` (it excludes the parens), so the whole `finditer` match FAILED and
#: NO substrate call was seen at all — the pin read GREEN while bash passed `resolve`:
#:
#:     bash …/auto-file-issue.sh 2>"$(mktemp)" resolve --title t   ->  STUB GOT: resolve
#:     bash …/auto-file-issue.sh 2>$(mktemp)   resolve --title t   ->  STUB GOT: resolve
#:     errf=$(mktemp); bash …/auto-file-issue.sh 2>"$errf" resolve  ->  STUB GOT: resolve
#:
#: This is the STEP's OWN idiom (`errf="$(mktemp)" … 2>"$errf"`), i.e. reachable by an
#: ordinary edit, which is why it is category A rather than a residual. ⛔ DECLARED AT ITS
#: REAL WIDTH, MEASURED (round 14 — the first declaration named only the suffix form and
#: was therefore narrower than the hole): a target the token class cannot read as ONE word
#: still reads GREEN, and bash really passes `resolve` on every one of these
#:
#:     bash …/auto-file-issue.sh 2>$(mktemp)x     resolve --title t   (suffix after the sub)
#:     bash …/auto-file-issue.sh 2>$((1+2))       resolve --title t   (arithmetic expansion)
#:     bash …/auto-file-issue.sh 2>"/tmp/a b"     resolve --title t   (a quoted target w/ a space)
#:     logf="/tmp/a b"; bash … 2>"$logf"         resolve --title t
#:     bash …/auto-file-issue.sh >"a;b" resolve       --title t   (quoted target, `;`/`)`/`|`/`&`)
#:     bash …/auto-file-issue.sh > >(cat) resolve      --title t   (PROCESS substitution)
#:     bash …/auto-file-issue.sh 2> >(cat >&2) resolve --title t
#:     bash …/auto-file-issue.sh < <(echo x) resolve   --title t
#:
#: The last three are the same class one step further out (#15023 review round 16 — MEASURED
#: GREEN on the pin while the recording stub received `ARG1=[resolve]`):
#: `>(…)`/`<(…)` is a target the token class cannot represent AT ALL, so `_REDIRECTION`
#: fails to match and the capture never starts (`findall(…)` -> `[]`), while a quoted target
#: carrying a metacharacter is flattened first and the capture lands on its remainder. Both
#: need the same quote-aware target skip as the members above, so they are declared here
#: WITH them rather than left implied covered by the space member.
#:
#: The mechanism is the same in each: the target is not one token this class can match, so
#: the verb capture either fails outright (`$((1+2))` — `\$\([^)]*\)` stops at the first `)`,
#: leaving `)` in the way) or lands on the WRONG word (a quoted target loses its quotes by
#: the time this regex runs, so the capture stops at the space and takes the remainder as
#: the verb). Closing it needs a quote-AWARE target skip on the pre-`_flatten` text, which is
#: a second lexer, not a regex tweak — declared rather than fabricated.
#: The shapes that DO work are measured too: `2>/dev/null`, `2>&1`, `2>&-`,
#: `2>"$(mktemp)"` (`mktemp` takes no argument), and `2>$(mktemp)` bare.
#: ⛔ AN OPERATOR ATTACHED TO THE PATH IS STILL A REDIRECTION (#15023 review round 11, P1 —
#: MEASURED). The first cut of the skip required `\s+` right after `.sh`, so
#: `…/auto-file-issue.sh</dev/null resolve` produced NO match at all — the capture never
#: started, the verb was invisible, and the pin read GREEN while bash passed `resolve` as
#: `$1` (recording stub). `>>/tmp/l` and `>/dev/null` attached the same way were also GREEN.
#: A space is therefore not required: the pattern walks redirection-or-whitespace tokens
#: after the path and only then takes the verb. `\b` keeps `auto-file-issue.shfoo` out, and
#: the token class is unchanged, so "the verb is the FIRST argument after the path" still
#: holds (row m3).
#: ⛔ AN UNFOLDED SUBSTITUTION IN THE VERB SLOT IS SKIPPED, NOT TAKEN AS THE VERB (#15023
#: review round 17, P1 — MEASURED, and the hole was in the CAPTURE, not in the fold).
#: `_fold_substitutions` leaves a body it cannot decide unfolded, which is correct — but the
#: token class excludes `(`, so the capture stopped at the substitution's own paren and took
#: the FRAGMENT `$` as "the FIRST argument after the path". `$` is not `resolve`, so the pin
#: read GREEN while bash dispatched a literal verb sitting one word further along. MEASURED
#: at `bbb81346c3a9` with a recording stub at `.github/scripts/auto-file-issue.sh` printing
#: `ARG1=[resolve]` on EVERY row below, pin GREEN on every one:
#:
#:     bash …/auto-file-issue.sh $(echo -n)         resolve --title t   (emits NOTHING)
#:     bash …/auto-file-issue.sh $(echo)            resolve --title t
#:     bash …/auto-file-issue.sh $(printf)          resolve --title t
#:     bash …/auto-file-issue.sh $(printf '%s' '')  resolve --title t
#:     bash …/auto-file-issue.sh $(true)            resolve --title t
#:     bash …/auto-file-issue.sh $(:)               resolve --title t
#:
#: Skipping the span is what the SHELL does for the UNQUOTED spelling: an empty unquoted
#: substitution word-splits away, so argv starts at the next literal token — which is the
#: token this arm then takes as the verb candidate. It is also why the fix does NOT fail
#: closed on a cut token (the first cut of this fix did, and it false-BLOCKed
#: `"$(echo resolve >&2)"` and `$(printf -v v …)` — both emit nothing, both correctly GREEN).
#: ⛔ ARITHMETIC EXPANSION IS NOT A COMMAND SUBSTITUTION (#15023 review round 17, cycle 2 —
#: MEASURED, and the first cut of THIS arm introduced a false BLOCK): `$((` is always
#: arithmetic in bash, always emits a non-empty numeric word, and always left `$1` numeric
#: — stub `ARGV: [1] [resolve] …` / `[3] [resolve] …` on `$((1))` / `$((1+2))`, where the
#: verb is NOT `resolve` and GREEN is the correct verdict. `(?!\()` is what keeps the arm off
#: it, and the rows below grade both directions.
#:
#: ⛔ DECLARED, NOT IMPLIED COVERED — every shape below was MEASURED GREEN on the pin while
#: bash really handed the substrate `resolve` as `$1`, and none of them is closed by this
#: arm. They are deliberate-obfuscation shapes, not drift edits, which is why they are
#: stated rather than chased with a second lexer:
#:
#:     bash …/auto-file-issue.sh $(echo $(echo $(echo -n)))  resolve --title t  (nesting >= 3)
#:     bash …/auto-file-issue.sh $(true '\)')                 resolve --title t  (`)` quoted)
#:     bash …/auto-file-issue.sh $(printf '%s' ')x' >/dev/null) resolve --title t  (`)` quoted)
#:     bash …/auto-file-issue.sh re$(echo -n)solve            --title t  (composition in ONE word)
#:     bash …/auto-file-issue.sh {resolve,}                   --title t  (brace expansion)
#:     bash …/auto-file-issue.s?                             resolve --title t  (PATHNAME expansion
#:                                                          of the PATH word — round 22)
#:
#: `(?:[^()]|\([^()]*\))*` reads ONE nested level, and that is its whole width — depths 3+
#: read GREEN because the arm stops matching and the capture falls back to the fragment. The
#: `)`-in-quoted-text members are the same limit one layer down: `_flatten` has removed the
#: quotes by the time this regex runs, so the span's real close cannot be told from a quoted
#: one. `_substitution_spans` reads all of these correctly on the PRE-flatten text, so the
#: real fix is to move the skip there; until it is, they are declared, and the rows in
#: (m2h-declared) keep the declaration honest in both directions.
#:
#: ⛔ AND THE OVER-BLOCKS, ALSO MEASURED AND DECLARED (this file accepts the over-block
#: direction only when it is STATED). Both hand bash a `$1` that is not `resolve`, so GREEN
#: would be correct and the pin reads RED:
#:
#:   `bash …/auto-file-issue.sh "$(echo -n)" resolve --title t`   →  stub `ARGV: [] [resolve] …`
#:   `bash …/auto-file-issue.sh "$(true)"   resolve --title t`   →  same (one EMPTY quoted word)
#:   `bash …/auto-file-issue.sh '$(echo -n)' resolve --title t`   →  stub `ARGV: [$(echo -n)] …`
#:   `bash …/auto-file-issue.sh '$(true)'    resolve --title t`   →  stub `ARGV: [$(true)] …`
#:
#: The first two are one EMPTY WORD (a quoted expansion is not word-split away); the last two
#: are not a substitution at all — SINGLE quotes make the text inert, so bash passes the
#: literal `$(echo -n)` — a DIFFERENT mechanism that the “empty quoted word” rationale above
#: does not describe. The arm cannot tell any of them from the unquoted spelling (again:
#: `_flatten` runs first), so it skips and takes the next literal token. Each is graded by a
#: row so a future quote-aware fix flips the rows and the prose together, not one of them.
#: A body that emits something non-empty is the same over-block (`$(cat f) resolve` — stub
#: `[resolve]`, pin RED, MEASURED); it is deliberate obfuscation and is graded too.
_SUBSTRATE_CALL_RE = re.compile(
    r"""auto-file-issue\.sh\b(?:""" + _REDIRECTION
    + r"""|\$\((?!\()(?:[^()]|\([^()]*\))*\)|\s)*(?P<verb>[^\s;|&<>()]+)""")
#: `$'…'` / `$"…"` introduce a QUOTED WORD whose `$` is not part of the word's value:
#: `re$'solve'` is `resolve` to bash (measured: `bash -c 'v=re$'"'"'solve'"'"'; echo "$v"'`
#: prints `resolve`). Dropping the `$` and keeping the quote lets the single strip below do
#: the work. A bare `$v` is a VARIABLE and is untouched here — it stays the declared
#: dataflow residual.
#: ⛔ AND THE ESCAPES INSIDE `$'…'` ARE DECODED, not merely unwrapped (#15023 review cycle
#: 10, P2 — MEASURED). `$'resolve'` contains no escape and was always caught; the ESCAPE
#: spellings were not, so this paragraph's "`$'resolve'` IS caught" claim was true only of
#: the escape-free member of its own class. `_ANSI_C_QUOTE_RE` + `_decode_ansi_c` decode
#: the value before the strip, so `$'\x72esolve'`, `$'\162esolve'` and `re$'\x73olve'` are
#: now the single word `resolve` and RED — MEASURED, row-graded.
_DOLLAR_QUOTE_RE = re.compile(r"""\$(["'])""")
#: ⛔ `$'…'` IS ANSI-C QUOTING — bash DECODES its escapes, so `$'\x72esolve'` and
#: `$'\162esolve'` are the single word `resolve` (#15023 review cycle 10, P2 — MEASURED,
#: six spellings, all live false PASSes). Dropping only the `$` left `\x72esolve` after the
#: quote/escape strip, which matches nothing: a red-arm resolve read GREEN while bash handed
#: the substrate `resolve` (`$'\x72esolve'` → `STUB GOT: resolve --title x`).
#:
#: This is the half of the escape class that is a property of the WORD SPELLING alone — it
#: needs no knowledge of which command consumes the word — so it is DECODED rather than
#: declared. The other half (an escape in a `printf` FORMAT, in a `printf %b` operand, or in
#: an `echo -e` operand) depends on the CONSUMING command's own option/format state and stays
#: declared, with its measured shapes, in `_expand_bindings`' residual list.
#:
#: The escape table is bash's (`bash(1)`, "ANSI-C Quoting"): \a \b \e \E \f \n \r \t \v
#: \\ \' \" \?, octal `\nnn` (up to 3 digits), `\xHH`, `\uHHHH`, `\UHHHHHHHH` and `\cx`. An
#: escape bash does not define is kept VERBATIM (bash passes `\q` through as `\q`), so an
#: unknown escape can neither invent a match nor lose one.
_ANSI_C_ESCAPES = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
    "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}
_ANSI_C_QUOTE_RE = re.compile(r"\$'((?:[^'\\]|\\.)*)'")


def _decode_ansi_c(text: str) -> str:
    r"""The value bash's ANSI-C quoting (`$'…'`) gives ``text``, decoded.

    ⛔ THIS IS BYTE SEMANTICS, NOT A CHARACTER TABLE (#15023 review cycle 11, two P2/A +
    two P3 — MEASURED against `bash -ec`). The first cut used the escape NAMES and got four
    things wrong, each a live false PASS or a fabricated word:

    * **A NUL TRUNCATES THE WORD.** bash holds the word in a C string, so `$'resolve\0x'`,
      `$'resolve\x00'` and `$'resolve\u0000'` are all the word `resolve` — the stub
      receives `resolve --title x`. Returning the decoded text verbatim read GREEN.
    * **AN OCTAL ESCAPE IS A `char`, mod 256.** `$'\562esolve'` is `resolve`: 0o562 = 370,
      and `370 & 0xFF` = 114 = `r` (verified with `od -An -c`). Wrapping it into a Unicode
      codepoint produced a word that matched nothing.
    * **`\cX` IS `TOUPPER(X) & 0x1f`, NOT `^ 0x40`.** The two agree for letters and diverge
      for everything else: `$'\c2esolve'` is `\x12esolve` to bash, while `^ 0x40` FABRICATES
      the word `resolve` — a false BLOCK this decoder manufactured out of nothing.
    * **`\U` IS BOUNDED.** A codepoint above `0x10FFFF` (`\U00110000`) raised `ValueError`, so
      a crafted input ERRORED the scan instead of being read. Such an escape is kept
      verbatim: bash emits raw UTF-8 bytes there, which is not a word this scan can match,
      and failing open to "undecided" beats raising.

    An escape bash does not define keeps its backslash, which is what bash passes
    (`$'\q'` is `\q`). ⚠️ It does NOT survive `_flatten`'s generic quote/escape strip, so
    `$'re\solve'` reaches the needle as `resolve` while bash's word is `re\solve` — an
    over-block (category B), measured, not a false PASS; this paragraph used to claim the
    opposite and was wrong.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch != "\\" or i + 1 >= len(text):
            out.append(ch)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt in _ANSI_C_ESCAPES:
            out.append(_ANSI_C_ESCAPES[nxt])
            i += 2
            continue
        if nxt == "x" or nxt == "u" or nxt == "U":
            width = {"x": 2, "u": 4, "U": 8}[nxt]
            m = re.match(rf"[0-9A-Fa-f]{{1,{width}}}", text[i + 2:])
            if m:
                code = int(m.group(0), 16)
                # ⛔ ABOVE 0x7FFFFFFF BASH EMITS **NOTHING** (#15023 review cycle 12, P1 —
                # MEASURED). The previous cut kept every `\U` above 0x10FFFF verbatim, on the
                # grounds that bash emits raw UTF-8 there. That is true only up to
                # 0x7FFFFFFF: `bash -c "v=\$'resolve\Uffffffff'; printf '%s' \"\$v\"" |
                # od -An -c` prints `r e s o l v e` — the escape contributes ZERO bytes, so the
                # word really IS `resolve` and keeping the escape verbatim certified a live
                # red-arm resolve GREEN. Sweep: 0x7FFFFFFF → 6 bytes, 0x80000000…0xFFFFFFFF →
                # 0 bytes. So the high quarter is DECODED, not kept.
                if code >= 0x80000000:
                    i += 2 + len(m.group(0))
                    continue
                # Between 0x10FFFF and 0x7FFFFFFF bash emits raw UTF-8, which `chr` cannot
                # represent — keep the escape verbatim (declared, undecided, never a crash).
                if code > 0x10FFFF:
                    out.append(ch)
                    i += 1
                    continue
                out.append(chr(code))
                i += 2 + len(m.group(0))
                continue
        elif nxt in "01234567":
            m = re.match(r"[0-7]{1,3}", text[i + 1:])
            if m:
                # ⛔ A `char`, mod 256 — `\562` is `r`, not U+0162.
                out.append(chr(int(m.group(0), 8) & 0xFF))
                i += 1 + len(m.group(0))
                continue
        elif nxt == "c" and i + 2 < len(text):
            target = text[i + 2]
            # ⛔ `TOCTRL` IS `TOUPPER(x) & 0x1f` **BYTE-WISE, AND `\c?` IS RUBOUT**
            # (#15023 review cycle 12, two P3 — MEASURED). `bash -c "v=\$'\c?'; printf
            # '%s' \"\$v\"" | od -An -tx1` prints `7f`, not `1f` — bash special-cases `?`.
            # And `.upper()` is not one character for every input: `\cß` raised
            # `TypeError: ord() expected a character, but string of length 2`, which
            # PROPAGATED OUT of `_ledger_resolve_scan` — breaking the "undecided, never a
            # crash" rule this decoder states above. A non-ASCII operand is kept verbatim
            # (undecided): bash works on bytes there, which is not a word this scan matches.
            if target == "?":
                out.append("\x7f")
                i += 3
                continue
            if target.isascii():
                out.append(chr(ord(target.upper()) & 0x1F))
                i += 3
                continue
        out.append(ch)
        out.append(nxt)
        i += 2
    # ⛔ A DECODED NUL TRUNCATES THE WORD, as bash's C strings do.
    return "".join(out).split("\0", 1)[0]


def _flatten(text: str, env: dict[str, str] | None = None) -> str:
    """The line with ANSI-C escapes DECODED, `$`-quotes unwrapped and quotes/escapes gone.

    ⛔ ONE SEAM, FOUR CALL SITES (#15023 review cycle 10, P2 — MEASURED). The
    `$'…'`-decode-then-strip sequence was hand-copied at each site, so a site that needed
    it could be missed — which is how `$'\x72esolve'` read GREEN while bash passed
    `resolve`. The pre-fix probes that model an OLDER reading (the crafted-row guard) keep
    their own sequence on purpose: they must read like the reader they describe, not like
    this one.

    ⛔ `env` EXPANDS THE BINDINGS **BEFORE** THE QUOTE STRIP, AND THAT ORDER IS THE FIX
    (#15023 review cycle 11, P2/A — MEASURED). Stripping first turned `"$x"lve` into the
    single token `$xlve`, which no binding matches, so the line read GREEN while bash
    CONCATENATES the word into `resolve` and closes the ledger:

        x=reso; bash .github/scripts/auto-file-issue.sh "$x"lve   ->  stub CMD=[resolve]
        x=reso; bash .github/scripts/auto-file-issue.sh $x"lve"   ->  stub CMD=[resolve]

    This is the same ordering rule the fold already documents one paragraph up: bash
    concatenates the parts of ONE word, so the substitution happens on the text that still
    has its quotes, and only then is the word flattened. EVERY caller passes `env`;
    `_collect_bindings` passes it when it flattens a stored VALUE, which is what makes
    `v=reso; v="$v"lve` store `resolve` (#15023 review round 12, P1 — MEASURED).
    """
    _decoded = _DOLLAR_QUOTE_RE.sub(
        r"\1", _ANSI_C_QUOTE_RE.sub(
            lambda m: _decode_ansi_c(m.group(1)), text))
    if env:
        _decoded = _expand_bindings(_decoded, env)
    return _QUOTES_AND_ESCAPES_RE.sub("", _decoded)
_QUOTES_AND_ESCAPES_RE = re.compile(r"""["'\\]""")
# ⛔ `resolve_ledger` IS MATCHED AS A CALL, NOT A MENTION (#15022 review cycle 12, P3).
# A bare substring red `echo "resolve_ledger: no ledger on a red reading"` — a prose
# mention on a non-comment line — so a trailing `:` or `=` (labelled prose, assignment)
# is excluded. A quoted prose MENTION followed by a space is still counted; that is
# declared rather than claimed closed.
_RESOLVE_HELPER_RE = re.compile(r"\bresolve_ledger\b(?!\s*[:=])")

#: ⛔ THE SUBSTRATE'S OWN LIBRARY ROUTES ARE ENTRY POINTS TOO (#15023 — MEASURED against
#: THIS base after #15022 landed, not carried over from the branch it replaced).
#: `.github/scripts/auto-file-issue.sh` supports library-only sourcing
#: (`if [ "${AUTO_FILE_LIB_ONLY:-0}" != "1" ]`, :452), so these need no obfuscation:
#:
#:     AUTO_FILE_LIB_ONLY=1 source .github/scripts/auto-file-issue.sh
#:     af_resolve "$drift_title" "closing on a red reading" || true
#:
#: `af_resolve` IS the resolve, `af_close_issue` IS the close (:323), and `af_main resolve`
#: is the documented dispatch the substrate forwards INTO `af_resolve` (its `usage` lists
#: `file|resolve`). MEASURED on a mutated copy of the real step, on the RED arm: EIGHT
#: spellings read GREEN before this constant existed and every one of them really closed the
#: ledger — `echo "$(af_resolve …)"`, `x="$(af_close_issue 5)"`, `bash -ec '…'`,
#: `env bash -c '…'`, `X=1 bash -c '…'`, `command eval '…'`, `exec bash -c '…'` and
#: `if …; then af_close_issue 5; fi`. (Eight is the enumeration's own length; the sentence
#: read ``SIX`` beside eight items and `#15023`'s review caught the contradiction. It is NOT
#: offered as the size of the class — `af_main resolve` and the `af_open_issue` →
#: `af_close_issue` pair are also GREEN on `#15022`'s scan and are graded by the crafted
#: rows, so a reader must not read EIGHT as "the whole population".) They go through the
#: FLATTENED text, which is why the
#: quote-blind strip already in this function is what makes each of those spelling-insensitive
#: rather than needing its own shell grammar.
#:
#: `(?!\s*[:=])` mirrors `_RESOLVE_HELPER_RE`: `af_close_issue:331` is a LABELLED prose
#: mention (the step's own comment block writes it that way), not a call. `af_main` is
#: qualified by `resolve` because the same dispatcher also runs `file`, the SAFE arm.
_LIBRARY_ROUTE_RE = re.compile(
    r"(?:\b(?:af_resolve|af_close_issue)\b|\baf_main\s+resolve\b)(?!\s*[:=])")
#: A simple `NAME=value` binding, with an optional `local`/`export`/`declare`/`readonly`
#: prefix (the step uses `local rc=0 errf line`). `(?![=])` keeps `==` comparisons out, and
#: the leading boundary keeps `[ "$x" = "y" ]` (a SPACE before `=`) out.
#:
#: ⛔ THE VALUE IS CAPTURED QUOTE-AWARE, NOT AS A BARE RUN (#15023 review, P2 — MEASURED).
#: A `[^\s;|&)]*` capture TRUNCATED every value at the first space, so `v=$(echo resolve)`
#: bound the string `$(echo` and `v=" resolve"` bound the EMPTY string — both left the pin
#: GREEN while bash passed `resolve` as `$1`. A quoted string and a command substitution are
#: captured whole, so the value is what bash would actually store.
_VALUE = r'''(?:"[^"]*"|'[^']*'|\$\([^)]*\)|[^\s;|&)])*'''
_ASSIGNMENT_RE = re.compile(
    # ⛔ A NAMEREF IS NOT AN ASSIGNMENT TO ITS OWN NAME (#15023 review round 23, P2/A —
    # MEASURED). `declare -n ref=v` fell through to the PLAIN-assignment alternative, which
    # bound `ref` to the literal text `v`, so `$ref` expanded to `v` (not `resolve`) — a
    # DECIDED WRONG VALUE, worse than an undecided one: the scan produced a confident GREEN
    # while bash dereferenced the nameref and passed `resolve`:
    #
    #     v=resolve; declare -n ref=v
    #     bash …/auto-file-issue.sh "$ref" --title t     ->  GREEN, bash ARG1=[resolve]
    #
    # ⛔ THE **IN-A-HELPER** SPELLING IS **NOT** CLOSED BY THIS ARM, and an earlier cut of this
    # comment said it was (#15023 review round 25, P1/A — MEASURED):
    #
    #     book() { local -n r=v; bash … "$r" --title t; }; v=resolve; book
    #         ->  still GREEN, bash ARG1=[resolve]
    #
    # `_any_ledger_resolve_in_order` builds a FRESH EMPTY `env` for a definition's body, so a
    # helper whose `local -n` target is bound at the CALL SITE is the already-declared
    # "a helper that … reads a step-level binding" residual — closing it means threading the
    # caller's arguments and environment into the body, a scope increase this lexical scan
    # declines. Declared, not implied covered; the row below grades the TOP-LEVEL spellings
    # only, and must not be read as covering this one.
    #
    # ⛔ THE ARM'S POSITION HAS NO EFFECT, AND ROUND 23 CLAIMED IT DID (#15023 review round 24,
    # P3/B — MEASURED: BOTH orderings of `nref`/`name2` capture `{'nref': 'ref_p',
    # 'nref_target': 'v'}` on `declare -n ref_p=v`, and the `local|export|declare|readonly`
    # alternative on its own cannot match that string at all, because it needs a NAME directly
    # after the keyword and `-n` is not one). The only alternative this arm shadows is
    # `name2`, the PLAIN assignment. The arm is first for readability, not for correctness —
    # stated here because "must stay FIRST" is a claim with nothing behind it, the class this
    # file deletes elsewhere.
    #
    # It binds the name to the UNRESOLVED reference `${target}`, so the fold dereferences it
    # at EXPANSION time — bash's rule — rather than freezing the value the target held when
    # the declaration ran. An unbound target keeps a `${target}` token that matches nothing
    # (still GREEN, still the declared unresolved-reference class).
    r"(?:^|(?<=[;|&(\s]))(?:local|declare|typeset)\s+-n\s+"
    r"(?P<nref>[A-Za-z_][A-Za-z0-9_]*)="
    r"(?P<nref_target>[A-Za-z_][A-Za-z0-9_]*)"
    r"|"
    r"(?:^|(?<=[;|&(\s]))(?:local|export|declare|readonly)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P<append>\+)?="
    r"(?!=)(?P<value>" + _VALUE + r")"
    r"|(?:^|(?<=[;|&(\s]))(?P<name2>[A-Za-z_][A-Za-z0-9_]*)(?P<append2>\+)?="
    r"(?!=)(?P<value2>" + _VALUE + r")")
#: `$NAME` / `${NAME}` — the reference forms bash expands. `$1`, `$@`, `$?` are NOT
#: matched: they are positionals/parameters, not bindings this scan can resolve.
_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
#: `${NAME:-literal}` / `${NAME:=literal}` / `${NAME-literal}` — bash substitutes the
#: literal when the name is unbound or (for `:` forms) empty. Decidable from the text.
_PARAM_DEFAULT_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:?[-=+?])([^}]*)\}")
#: `` `cmd` `` is `$(cmd)` in bash (`bash(1)`, COMMAND SUBSTITUTION: "the command … may be
#: replaced by `` `command` ``"), so the two spellings are ONE class and folding only the
#: modern one left the same ledger close GREEN (#15023 review — MEASURED). The opening
#: fence used to come from `$(` alone, so a backtick substitution was never even offered to
#: the decidable fold:
#:
#:     verb_probe=`echo resolve`; bash …/auto-file-issue.sh "$verb_probe"   ->  GREEN
#:
#: while bash really closed the ledger on the red arm (a recording stub printed
#: `resolve --title t`). Normalising the SPELLING here, rather than duplicating the
#: echo/printf decision, keeps one decider for both — a second pattern is how the two
#: drift apart. Residual, stated rather than hidden: `_BACKTICK_SUBST_RE` matches the fence
#: wherever it finds one, so a deliberately ESCAPED pair (a fence preceded by a backslash,
#: which bash passes through as literal text) is folded too — MEASURED RED, category B
#: (over-block), and no such spelling exists in the step.
_BACKTICK_SUBST_RE = re.compile(r"`([^`]*)`")

#: The command in a substitution body whose OUTPUT is decidable: `echo …` and
#: `printf …` emit their arguments.
#:
#: ⛔ `printf` IS MATCHED WITHOUT PINNING ITS FORMAT (#15023 review cycle 4, P2 — MEASURED).
#: The arm used to require the format to be exactly `%s`, so the most ORDINARY spelling —
#: `$(printf '%s\n' resolve)` — read GREEN while bash handed the substrate `resolve`: a
#: false PASS in the one direction this pin exists to refuse. The format is inspected in
#: `_emitted_word` instead: a format carrying a directive takes its output from the NEXT
#: argument, and a format with no directive IS the output (`printf 'resolve'` prints
#: `resolve` — MEASURED with `od -c`).
_EMITTER_RE = re.compile(
    r"^\s*(?P<cmd>(?:[^\s/]*/)*(?:echo|printf))\s+(?P<args>.*)$", re.S)
#: Words that may sit BEFORE the emitter without changing which command runs, so they are
#: stripped before the emitter is looked for. `{`, `(`, `then`, `do` and `else` are grammar;
#: `command`/`builtin`/`exec`/`eval`/`!` are prefix builtins.
#:
#: ⛔ REQUIRING THE EMITTER AT WORD 0 HID THE VERB BEHIND `$(` (#15023 review, P2 —
#: MEASURED). `$(command echo resolve)`, `$( { echo resolve; } )`, `$(x=1 echo resolve)`,
#: `$(if true; then echo resolve; fi)`, `$(/bin/echo resolve)` and `$(eval echo resolve)` all
#: hand the substrate `resolve` while the scan left the span unfolded — the same false-PASS
#: shape the multi-command work closed, one member over. The decision is lexical: none of
#: these prefixes changes what the emitter prints.
_PREFIX_WORDS = {"command", "builtin", "exec", "eval", "!", "then", "do", "else",
                 "env", "time", "nohup", "nice"}
_PREFIX_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=(?!=)\S*")
#: A REDIRECTION TOKEN — the operator with an fd number and (usually) its target.
#: ⛔ IT IS NOT A WORD BASH PASSES (#15023 review round 18, P1 — MEASURED).
#: `_emitted_word("echo 2>/dev/null resolve")` answered `2>/dev/null`, i.e. it returned the
#: REDIRECT as the emitted word; the fold then put that token in verb position, where the
#: needle matched nothing, and `$(echo 2>/dev/null resolve)` read GREEN while bash removed the
#: redirect and handed the substrate `resolve` (recording stub: `ARG1=[resolve]`). Measured
#: through the same root: `$(echo 2>&1 resolve)`, `$(printf 2>/dev/null %s resolve)`, and —
#: as a LEADING redirect before the emitter — `$(2>/dev/null echo resolve)` and
#: `$(</dev/null echo resolve)`, which reached no emitter at all and left the verb behind `$(`.
#: A quoted `">"` is TEXT, so only an unquoted token may match (checked by the caller).
#: ⛔ THE OPERATOR SET IS BASH'S, NOT THE SUBSET WE HAPPENED TO NEED (#15023 review round 19,
#: P1 — MEASURED). `>|` (the noclobber override) and `{varname}>` (a run-time descriptor) were
#: missing, so `bash …/auto-file-issue.sh >| /dev/null resolve --title t` and
#: `… {fd}>/dev/null resolve --title t` read GREEN while the substrate received `resolve` —
#: in the second the fd form was even captured AS the verb.
_REDIRECT_OP_RE = re.compile(
    r"^(?:[0-9]*|\{[A-Za-z_][A-Za-z0-9_]*\})(?:&>>|&>|<<<|<<|<>|>>|>&|<&|>\||>|<)")


def _strip_redirect_tokens(words: list[str]) -> list[str]:
    """`words` with every redirection and its target removed."""
    out: list[str] = []
    i = 0
    while i < len(words):
        tok = words[i]
        if tok[:1] in "'\"":                 # a quoted `>` is text, not an operator
            out.append(tok)
            i += 1
            continue
        bare = _unquoted(tok)
        m = _REDIRECT_OP_RE.match(bare)
        if m is None:
            out.append(tok)
            i += 1
            continue
        i += 2 if m.end() == len(bare) and i + 1 < len(words) else 1
    return out


def _strip_prefix_words(body: str) -> str:
    """Drop leading words/groups that do not change which command runs."""
    body = body.strip()
    while True:
        m = _PREFIX_ASSIGN_RE.match(body)
        if m is not None:
            body = body[m.end():].lstrip()
            continue
        # ⛔ A LEADING REDIRECTION IS NOT A COMMAND WORD (#15023 review round 18, P1 —
        # MEASURED). `2>/dev/null echo resolve` and `</dev/null echo resolve` never reached
        # the emitter here, so the span stayed unfolded and the verb hid behind `$(` while
        # bash ran `echo resolve` (stub: `ARG1=[resolve]`).
        # ⛔ AND THE TARGET MAY BE SEPARATED BY A SPACE (#15023 review round 19, P1 —
        # MEASURED): `< /dev/null echo resolve`, `2> /dev/null echo resolve` and
        # `2>& 1 echo resolve` are ordinary spellings, and a glued-only target left the
        # FILENAME in command position and the verb behind `$(` — GREEN on all three while the
        # substrate received `resolve`. The target is consumed whether attached or spaced.
        m = re.match(
            r"^(?:[0-9]*|\{[A-Za-z_][A-Za-z0-9_]*\})"
            r"(?:&>>|&>|<<<|<<|<>|>>|>&|<&|>\||>|<)\s*(?:[^\s;|&]+\s+)?", body)
        if m is not None:
            body = body[m.end():]
            continue
        m = re.match(r"^[{}()!]\s*", body)
        if m is not None:
            body = body[m.end():]
            continue
        m = re.match(r"^([^\s;|&]+)\s+", body)
        # ⛔ THE PREFIX IS MATCHED BY BASE NAME, AND ITS `--` IS CONSUMED (#15023 review
        # round 18, P3 — MEASURED). Exact spelling left `$(/usr/bin/env echo resolve)` and
        # `$(env -- echo resolve)` GREEN while bash handed the substrate `resolve`, and the
        # docstring above advertises `$(/bin/echo resolve)` as decidable, so the class read
        # closed. `--` is the prefix command's own end-of-options marker, never an operand
        # of the EMITTER — the `_ECHO_OPTION_RE` rule that keeps `echo -- resolve` intact is
        # untouched, because this branch only runs after a PREFIX word matched.
        if m is not None and _unquoted(m.group(1)).rsplit("/", 1)[-1] in _PREFIX_WORDS:
            body = body[m.end():]
            # ⛔ A PREFIX COMMAND'S OWN OPTIONS AND ASSIGNMENTS ARE ALSO INERT
            # (#15023 review, P2 — MEASURED): `env FOO=1 echo resolve`,
            # `env -i echo resolve` and `time -p echo resolve` all emit `resolve`, and
            # leaving `-i`/`FOO=1` in front made the emitter unmatchable, so the span was
            # left unfolded and the verb hidden behind `$(`.
            while True:
                mm = _PREFIX_ASSIGN_RE.match(body)
                if mm is not None:
                    body = body[mm.end():].lstrip()
                    continue
                mm = re.match(r"^(?:--|-[^\s;|&]*)\s+", body)
                if mm is not None:
                    body = body[mm.end():]
                    continue
                break
            continue
        return body
#: Leading options `echo` CONSUMES, so they are not the emitted word. `--` is deliberately
#: NOT stripped: `echo -- resolve` prints `-- resolve` (MEASURED with `od -c`), so treating
#: it as an option would create a new false BLOCK.
_ECHO_OPTION_RE = re.compile(r"-[neE]+")
#: Arguments of an emitter, tokenised so a QUOTED argument stays one word: a plain
#: `.split()` breaks `printf '%s ' resolve` at the space INSIDE the quotes, which made the
#: format `'%s` and the operand empty (#15023 review cycle 4, P2 — MEASURED).
#: ⛔ A MAXIMAL RUN IS ONE ARGUMENT (#15023 review cycle 4, P2 — MEASURED, REGRESSION).
#: bash CONCATENATES adjacent quoted segments, so `"res""olve"` is the single word
#: `resolve`. An earlier cut tokenised each quoted run separately, so `_emitted_word` saw
#: `res`, and `$(echo "res""olve")` — RED before that cut — went GREEN on a live red-arm
#: resolve. A token is therefore a run of unquoted characters AND quoted segments, which is
#: what bash' word model says.
_ARG_TOKEN_RE = re.compile(r'''(?:[^\s"']|"[^"]*"|'[^']*')+''')


def _split_args(args: str) -> list[str]:
    """Split an emitter's argument list into WORD tokens, as bash sees them.

    Quotes are KEPT in the returned token (`"resolve"`), because the value is inserted
    back into the text and flattened by the caller exactly as the rest of the line is —
    stripping here would lose `re$'solve'`, which only normalises correctly after the
    `$'…'` handling. Use `_unquoted` for CLASSIFICATION only.
    """
    return _ARG_TOKEN_RE.findall(args)


def _unquoted(tok: str) -> str:
    """The token with its quote characters removed, for CLASSIFICATION only."""
    return tok.replace('"', "").replace("'", "")


def _substitution_spans(text: str):
    """Yield ``(start, end, body)`` for each BALANCED, quote-terminated ``$( — )``.

    ⛔ `[^)]*` WAS NOT A SPAN SCANNER (#15023 review cycle 2, P3 — MEASURED). It stopped at
    the first `)` regardless of nesting or quoting, so `$(echo "res)olve")` was "folded" to
    `resolve` — a FALSE BLOCK on a word bash really emits as `res)olve` — while
    `$(echo "$(echo resolve)")` folded to `$(echo` and read GREEN on a substitution that
    does emit `resolve`. Walking with quote state and paren depth fixes both directions.

    An UNTERMINATED or unbalanced span is not yielded at all, which leaves it in the text
    unfolded — the fail-closed choice, since a span this scanner cannot read is one it must
    not guess about.
    """
    i = 0
    while True:
        i = text.find("$(", i)
        if i < 0:
            return
        j, depth, quote = i + 2, 1, None
        while j < len(text):
            ch = text[j]
            if quote:
                if ch == quote:
                    quote = None
            elif ch in "'\"":
                quote = ch
            elif ch == "\\":
                j += 1                      # skip the escaped character
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    yield i, j + 1, text[i + 2:j]
                    break
            j += 1
        else:
            return                          # unterminated — fold nothing more
        i = j + 1


def _body_is_single_command(body: str) -> bool:
    """True when `body` holds ONE command, so folding it to a single word is SOUND.

    ⛔ FOLDING A MULTI-COMMAND BODY DELETES THE REST OF IT (#15023 review, P1 — MEASURED).
    `_fold_substitutions` replaced the whole `$( … )` span with the FIRST word the body
    emits, so this RED-arm line

        x=$(echo hi; bash .github/scripts/auto-file-issue.sh resolve --title t)

    was rewritten to `x=hi;` — the live red-arm resolve VANISHED before the needle saw
    it, and the pin certified GREEN (`61 passed`). Same for `&&`, `||`, `|`, `&`, the
    backtick spelling, and `x=$(echo hi; af_close_issue 5)`. That is the #2140 hazard this
    file exists to refuse, arriving through the folding that exists to CLOSE a different
    spelling.

    A body that runs more than one command is UNDECIDABLE by this reader, so it is left
    UNFOLDED — the fail-closed direction: the needle then reads the raw body text and
    counts the resolve. `;`, `|` and `&` are honoured only when UNQUOTED, so `$(echo ';')`
    still folds.
    """
    stripped = body.strip()
    # A logical line has already been joined, so a newline left in the body is a second
    # command, not a wrapped one.
    if "\n" in stripped:
        return False
    i = 0
    quote = ""
    while i < len(stripped):
        ch = stripped[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "\\":
            i += 2
            continue
        elif ch in ";|&":
            # ⛔ `&>` / `N>&M` / `N<&M` ARE REDIRECTIONS, NOT SEPARATORS (#15023 review round
            # 16, P1 — MEASURED). Returning False here made `echo resolve 2>&1` a
            # MULTI-command body, which routed it through `_first_word_of`; that path only
            # read `resolve` because `_split_commands` had torn `2>&1` in half — so fixing
            # the tear alone turned `$(echo resolve 2>&1)` GREEN, a NEW false PASS on a line
            # bash really resolves. The two readers must agree on what a separator is.
            if ch == "&" and (
                stripped.startswith("&>", i)
                or (i and stripped[i - 1] in "<>")
            ):
                i += 1
                continue
            return False
        i += 1
    return True


def _decided_word(tok: str, env: dict[str, str] | None) -> str | None:
    """The value ``tok`` will pass, as this scan can decide it — or None if it cannot.

    ⛔ THE OPTION / EMPTY-WORD / FORMAT CLASSIFIERS MUST READ THE VALUE, NOT THE SPELLING
    (#15023 review cycle 9, P2 — MEASURED, four shapes, all live false PASSes).
    `_emitted_word` classified `words[0]` AS WRITTEN, so an option, an empty word or a
    printf FORMAT held in a binding was judged by its SPELLING — `"$fmt_probe"` carries no
    `%` and is not an option — and the branch then returned THAT REFERENCE as the emitted
    word. The fold replaced the whole `$( … )` span with it, DELETING the operand bash
    really passes, and the later expansion turned the reference into `%s`, which matches
    nothing. Ground truth is a recording stub substituted for the substrate (`bash -ec`):

        fmt_probe=%s;  … auto-file-issue.sh $(printf "$fmt_probe" resolve) --title x
            -> STUB GOT: resolve --title x   ·   pin: GREEN
        opt_probe=-n;  … auto-file-issue.sh $(echo   "$opt_probe" resolve) --title x
            -> STUB GOT: resolve --title x   ·   pin: GREEN
        e_probe=;      … auto-file-issue.sh $(echo   "$e_probe"   resolve) --title x
            -> STUB GOT: resolve --title x   ·   pin: GREEN
        fl_probe=--;   … auto-file-issue.sh $(printf "$fl_probe" %s resolve) --title x
            -> STUB GOT: resolve --title x   ·   pin: GREEN

    This is the exact mirror of the cycle-1 fix: there the substitution ARRIVED through a
    binding; here the binding arrives INSIDE the substitution's own argument list, and the
    classifier — which runs before the expansion pass — never saw its value.

    ``None`` means a reference survived the expansion (no binding for it, or one this scan
    does not model), so the CALLER must choose the fail-closed direction rather than fold a
    guess: the reference is kept as the word (it matches nothing, so it can never invent a
    match), while a classification that would DELETE an operand treats it as present.
    """
    view = _unquoted(tok)
    if env:
        view = _expand_bindings(view, env)
    # A `$` left after the expansion is a reference this scan could not resolve — bash may
    # pass anything there, so it is not decidable (conservative by construction).
    # ⛔ THIS GUARD IS GRADED (#15023 review round 23, P3/B — MEASURED: removing it left the
    # whole suite green). It is NOT cosmetic — it is what keeps the TWO DECLARED OVER-BLOCK
    # CHANNELS red. Without it an unresolved reference in the emitter's OPTION position
    # (`$(echo "$ambient_opt" resolve)`) and in its FORMAT position (`$(printf
    # "$ambient_fmt" resolve)`) both fold to `resolve` and go GREEN — so a future
    # "simplification" would silently delete two declared over-blocks with nothing to fail.
    # The row is
    # `test_the_undecidable_reference_guard_keeps_the_two_emitter_over_blocks_red`.
    return None if "$" in view else view


def _emitted_word(body: str, env: dict[str, str] | None = None) -> str | None:
    """The single word this substitution body would emit, or None if undecidable.

    ``env`` carries the bindings on the step so far (see `_collect_bindings`), because the
    emitter's own argument list may hold an option, an empty word or a printf format in a
    VARIABLE — classified by its VALUE via `_decided_word`, never by its spelling.
    """
    # ⛔ A MULTI-COMMAND BODY IS UNDECIDABLE, AND FOLDING IT IS A FALSE PASS (#15023
    # review, P1 — MEASURED, see `_body_is_single_command`). Checked BEFORE the body's own
    # substitutions are folded, so the decision is about the SHELL's command structure, not
    # about what the fold happens to produce.
    if not _body_is_single_command(body):
        return None
    # ⛔ FOLD THIS BODY'S OWN SUBSTITUTIONS FIRST (#15023 review cycle 2, P3 — MEASURED).
    # `$(echo "$(echo resolve)")` emits `resolve`; without this the outer body's first
    # word was `$(echo`, which both read GREEN and MANGLED the text it replaced.
    for _ in range(4):
        folded = _fold_substitutions(body, env)
        if folded == body:
            break
        body = folded
    # ⛔ THE DIVERSION RULE MUST RUN ON THE RAW BODY, BEFORE THE PREFIX STRIP (#15023 review
    # round 19, P2/B — MEASURED). `_first_word_of` skipped a command whose stdout is
    # redirected, but this path did not, so `$(echo resolve >&2)` — which captures NOTHING and
    # is a correct GREEN — was folded to `resolve` and read RED. Running the same predicate
    # here keeps the over-block the safe rows already assert, and is what lets
    # `$(echo resolve 2>&1)` keep reading RED (fd 2 is not a diversion, so the word really
    # reaches the caller). ⛔ AND IT RUNS **BEFORE** `_strip_prefix_words`: that stripper now
    # deletes a LEADING redirect, so `$(>/dev/null echo resolve)` was stripped to
    # `echo resolve`, folded to `resolve` and read RED — a false BLOCK this commit would
    # otherwise have introduced. The predicate needs the redirect still in the text.
    if _stdout_redirected(body):
        return None
    body = _strip_prefix_words(body)
    m = _EMITTER_RE.match(body)
    if m is None:
        return None
    words = _split_args(m.group("args"))
    # ⛔ A REDIRECTION IS NOT AN ARGUMENT (#15023 review round 18, P1 — MEASURED).
    # `echo 2>/dev/null resolve` printed the redirect into the return value, so the fold put
    # `2>/dev/null` in verb position and the live `resolve` behind it went unseen.
    words = _strip_redirect_tokens(words)
    if not words:
        return None
    # ⛔ AN EMITTER WHOSE ARGUMENT IS STILL A SUBSTITUTION IS NOT DECIDABLE (#15023 review
    # cycle 3, P1 — MEASURED at `e5c03aa6`). The multi-command guard and the additive fold
    # close the body that RUNS two commands; this is ONE command carrying a live call in its
    # ARGUMENT, which neither touches:
    #
    #     x_probe=$(echo   $(bash .github/scripts/auto-file-issue.sh resolve --title t))
    #     x_probe=$(printf %s $(bash .github/scripts/auto-file-issue.sh resolve --title t))
    #
    # Each folded to `x_probe=$(echo` / `x_probe=$(printf` — the path, the verb and the
    # closing paren DELETED — and the REAL pin PASSED end-to-end (GREEN) while bash really
    # resolved the ledger. The first word here is a FRAGMENT of an inner substitution, which
    # is not a word bash would ever emit, so folding on it is a guess.
    #
    # The body's own substitutions are folded first (the loop above), so a body that CAN
    # resolve to a literal — `$(echo "$(echo resolve)")` — has no `$(` left here and still
    # folds. Only an inner span this reader could not decide survives, and returning None
    # leaves the WHOLE span unfolded so the needle reads its raw text and counts the call.
    #
    # ⛔ CHECKED BEFORE THE echo/printf SPLIT, for BOTH emitters: an earlier cut placed it
    # inside the `echo` arm only, so `printf %s $(…)` stayed GREEN (MEASURED).
    if "$(" in m.group("args"):
        return None
    # ⛔ THE EMITTER MAY BE PATH-QUALIFIED (#15023 review, P2 — MEASURED):
    # `/bin/echo` and `/usr/bin/printf` are the same commands, so the BASE NAME
    # decides which branch runs.
    if m.group("cmd").rsplit("/", 1)[-1] == "echo":
        # ⛔ `echo` CONSUMES ITS LEADING OPTIONS (#15023 review cycle 2, P3 — MEASURED):
        # `$(echo -n resolve)` emits `resolve`, but taking the first word folded `-n` and
        # read GREEN on a live red-arm resolve. Classification uses the UNQUOTED view so
        # `echo "-n" resolve` is still an option.
        # ⛔ AND THE OPTION AND THE EMPTY WORD MAY BE HELD IN A BINDING (#15023 review
        # cycle 9, P2 — MEASURED, see `_decided_word`): `opt_probe=-n` / `e_probe=` bound
        # on an earlier line left `$(echo "$opt_probe" resolve)` and `$(echo "$e_probe"
        # resolve)` GREEN while bash passed `resolve`. An UNDECIDABLE word is consumed as
        # though it MIGHT be an option — the direction that keeps the operand visible.
        while words:
            _view = _decided_word(words[0], env)
            if _view is None or _view == "" or _ECHO_OPTION_RE.fullmatch(_view):
                words = words[1:]
                continue
            break
        return words[0] if words else None
    # printf: ⛔ IT CONSUMES `--` AND `-v` (unlike `echo`, where `--` is PRINTED — the two
    # differ and the difference was measured). `$(printf -- '%s\n' resolve)` emits
    # `resolve`; a `-v NAME` assignment emits NOTHING, so it must not be folded
    # (#15023 review, P2 — MEASURED: both read GREEN before this).
    # ⛔ `--`, `-v NAME` AND THE FORMAT ARE ALL CLASSIFIED BY VALUE, NOT BY SPELLING
    # (#15023 review cycle 9, P2 — MEASURED, see `_decided_word`). Two live false PASSes
    # sat here: a FORMAT in a binding (`fmt_probe=%s`) carried no `%` to this test, and a
    # `--` in a binding was never consumed. Both returned the REFERENCE as the emitted
    # word, which DELETED the operand bash passes `resolve` in.
    while words and _decided_word(words[0], env) == "--":
        words = words[1:]
    if words:
        _flag = _decided_word(words[0], env)
        # A `-v NAME` assignment emits NOTHING, so it must not be folded. An UNDECIDABLE
        # first word is checked as a possible `-v`, but the format test below still sees
        # it — see the note there.
        if _flag is not None and _flag.startswith("-v"):
            return None
    if not words:
        return None
    # The FORMAT is the first argument. A directive (`%s`, `%s\n`, `%d`, …) takes its
    # output from the NEXT argument; a format with no directive IS the output. A directive
    # with no operand is not folded (`printf '100%'`) — the conservative choice.
    # ⛔ AN UNDECIDABLE FORMAT IS TREATED AS DIRECTIVE-CAPABLE (#15023 review cycle 9, P2 —
    # MEASURED). Leaving the span unfolded keeps the token after the path `$(printf`, which
    # matches NOTHING — a false PASS, the one direction this pin must not take. Taking the
    # operand at worst over-blocks (category B) when the unresolved format carried no
    # directive. `-v` is checked above and still emits nothing.
    _format = _decided_word(words[0], env)
    # ⛔ A FORMAT IS A TEMPLATE, NOT A CHOICE (#15023 review round 11, P1 — MEASURED).
    # The earlier model — "a directive takes its output from the NEXT argument" — is FALSE
    # for any format carrying literal text AROUND the directive, and the fold then DELETED
    # the literal prefix. Four live false PASSes on the real step, each with a recording stub
    # proving bash handed the substrate the verb as `$1`:
    #
    #     $(printf 'res%s' olve)          -> bash emits `resolve`, pin read GREEN
    #     $(printf '%s%s' re solve)       -> `resolve`,                       GREEN
    #     $(printf 're%s' solve)          -> `resolve`,                       GREEN
    #     $(printf 'resolve%s' '')        -> `resolve`,                       GREEN
    #
    # The output is computed the way bash computes it — the format is a TEMPLATE whose
    # directives are replaced by operands in order, and bash REPEATS the format while
    # operands remain (`printf '%s\n' '' resolve` prints two lines) — and then the two
    # command-substitution rules are applied: trailing newlines are stripped, and an
    # UNQUOTED substitution is word-split, so only the first field reaches `$1`.
    #
    # ⛔ THE EMPTY-OPERAND SKIP BELONGS ONLY TO THE UNDECIDABLE-FORMAT FALLBACK (#15023
    # review round 11, P2 — MEASURED). It used to run for every directive-bearing format, so
    # `$(printf 'resolve%s' '')` dropped the `''` the directive really consumes and fell
    # through to "no operands left". An empty operand is CONSUMED by its directive.
    if _format is not None:
        if "%" in _format:
            _ops: list[str] = []
            _all_decided = True
            for _w in words[1:]:
                _d = _decided_word(_w, env)
                if _d is None:
                    _all_decided = False
                    break
                _ops.append(_d)
            if _all_decided:
                _emitted = _printf_template(_format, _ops)
                if _emitted is not None:
                    return _emitted
        else:
            # A format with no directive IS the output (`printf 'resolve'` prints resolve).
            return words[0]
    # The FALLBACK: an undecidable format is treated as directive-capable (it might carry
    # one), so the first non-empty operand is the conservative word — leaving the span
    # unfolded would keep `$(printf` in the token position, which matches NOTHING, and that
    # is the false-PASS direction this pin must not take. Over-blocking is category B.
    rest = words[1:]
    while rest and _decided_word(rest[0], env) == "":
        rest = rest[1:]
    return rest[0] if rest else None


#: Bash's `printf` format escapes that decode to one character. `\xHH`, `\0nnn` and
#: `\uXXXX` are NOT modelled — `_printf_template` bails on them rather than emit text bash
#: would transform, because a transformed operand could hide the word bash really produces.
_PRINTF_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b",
                   "f": "\f", "v": "\v", "\\": "\\", '"': '"', "'": "'"}


def _printf_template(fmt: str, operands: list[str]) -> str | None:
    """The first WORD bash's `printf` hands on for ``fmt`` and ``operands``, or None.

    ⛔ THE FORMAT IS A TEMPLATE, NOT A CHOICE (#15023 review round 11, P1 — MEASURED).
    The earlier model took "the operand" whenever the format carried a directive, which
    DELETED the literal text around it: `printf 'res%s' olve` emits `resolve` (MEASURED)
    and the pin read GREEN on a live red-arm resolve. So the template is walked: a literal
    character is emitted, a directive consumes the next operand, `%%` is a `%`, and the
    format REPEATS while operands remain — which is what bash does (`printf '%s\n' ''
    resolve` prints two lines, MEASURED). Then the command-substitution rules: trailing
    newlines are stripped, and an UNQUOTED substitution is WORD-SPLIT, so only the FIRST
    FIELD reaches `$1`.

    ⛔ THAT LAST RULE IS WHY ONE DECLARED OVER-BLOCK IS NOW A CORRECT GREEN: for
    `$(printf 'hello %s' resolve)` bash hands over TWO words and `$1` is `hello`, so reding
    the line was the false BLOCK, not the fold. MEASURED with a recording stub.
    """
    out: list[str] = []
    idx = 0
    while idx < len(operands):
        i = 0
        consumed = 0
        while i < len(fmt):
            ch = fmt[i]
            if ch == "\\":
                nxt = fmt[i + 1:i + 2]
                if nxt in _PRINTF_ESCAPES:
                    out.append(_PRINTF_ESCAPES[nxt])
                    i += 2
                    continue
                if nxt.isdigit() or nxt in ("x", "u", "U"):
                    return None      # a byte/unicode escape: not modelled, so not folded
                out.append(ch)
                i += 1
                continue
            if ch != "%":
                out.append(ch)
                i += 1
                continue
            if fmt[i + 1:i + 2] == "%":
                out.append("%")      # `%%` consumes no operand
                i += 2
                continue
            # A conversion: `%c` and a PRECISION take a PREFIX of the operand — bash emits
            # `res` for `%.3s resolve` and `r` for `%c resolve` (MEASURED). Emitting the
            # operand verbatim red an artifact where bash passes `res`: a false BLOCK that
            # contradicted the "computed the way bash computes it" claim above. Width is
            # ignored on purpose — it only pads with spaces, and an unquoted substitution is
            # word-split, so the first field is unaffected.
            j = i + 1
            while j < len(fmt) and fmt[j] in "-+ #0":
                j += 1
            # ⛔ A `*` WIDTH (OR PRECISION) CONSUMES AN OPERAND (#15023 review round 18, P3 —
            # MEASURED). The walker ignored it, so `printf %*s 7 resolve` folded to
            # `7sresolves` while bash printed `resolve` — the span was left unfolded and the
            # pin read GREEN on a live red-arm resolve (stub: `ARG1=[resolve]`).
            while j < len(fmt) and fmt[j] == "*":
                if idx < len(operands):
                    idx += 1
                j += 1
            _prec = None
            if j < len(fmt) and fmt[j] == ".":
                j += 1
                if j < len(fmt) and fmt[j] == "*":
                    # ⛔ `.*` TAKES ITS PRECISION FROM AN OPERAND, like `*` takes a WIDTH
                    # (#15023 review round 18, P3 — MEASURED: `printf '%.*s' 3 resolve`
                    # prints `res`). Treating it as precision 0 emitted the empty string.
                    if idx < len(operands):
                        try:
                            _prec = int(operands[idx])
                        except ValueError:
                            return None
                        idx += 1
                    j += 1
                else:
                    k = j
                    while j < len(fmt) and fmt[j].isdigit():
                        j += 1
                    _prec = int(fmt[k:j]) if j > k else 0
            while j < len(fmt) and fmt[j].isdigit():
                j += 1
            _conv = fmt[j:j + 1]
            # ⛔ AN EXHAUSTED OPERAND IS THE EMPTY STRING, NOT AN IndexError (#15023 review
            # round 12, P1 — MEASURED). `printf '%s%s' resolve` emits `resolve` (bash
            # substitutes nothing for the second directive), and indexing past the list
            # raised instead of deciding — a helper crash where the pin owes a verdict.
            _operand = operands[idx] if idx < len(operands) else ""
            if idx < len(operands):
                idx += 1
            if _conv == "c":
                out.append(_operand[:1])
            elif _prec is not None:
                out.append(_operand[:_prec])
            else:
                out.append(_operand)
            consumed += 1
            i = j + 1
        if consumed == 0:
            break                        # a format with no directive emits once
    text = "".join(out).rstrip("\n")     # command substitution strips trailing newlines
    fields = text.split()                # an unquoted substitution is word-split
    return fields[0] if fields else None


def _split_commands(body: str, keep_pipes: bool = False) -> list[str]:
    """Split a substitution body into commands at UNQUOTED `;`, `|`, `&` and newline.

    `keep_pipes=True` splits at `;`, `&` and newline but NOT at a single `|`, so the pieces
    are STATEMENTS (each of which may be a pipeline) rather than stages — what
    `_first_word_of` needs, because a pipeline's output is its LAST stage's and treating the
    stages as sequential commands hides a later `echo resolve` (#15023 review round 19, A1).
    `||` is still one separator in both modes.
    """
    parts: list[str] = []
    cur: list[str] = []
    quote = None
    i = 0
    while i < len(body):
        ch = body[i]
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif ch == "\\":
            cur.append(ch)
            if i + 1 < len(body):
                i += 1
                cur.append(body[i])
        elif ch == "&" and (
            body.startswith("&>", i)
            # ⛔ `N>&M` IS ONE OPERATOR TOO (#15023 review round 16, P1 — MEASURED). Only
            # `&>` was spared, so `echo hi 2>&1 >/dev/null` was torn at the `&` into
            # `echo hi 2>` + `1 >/dev/null`: the FIRST fragment reports fd 2, so
            # `_stdout_redirected` said "not stdout", its `hi` was prepended, and
            # `$(echo hi 2>&1 >/dev/null; echo resolve)` read GREEN while bash passed
            # `resolve`. A `&` IMMEDIATELY PRECEDED by `>` is the duplicate operator's own
            # body, never a separator.
            or (i and body[i - 1] == "<")
            or (i and body[i - 1] == ">")
        ):
            # ⛔ `&>` IS A REDIRECTION, NOT A COMMAND SEPARATOR (#15023 review round 16,
            # P1 — MEASURED). Splitting on the `&` tore `echo hi &>/dev/null` into
            # `echo hi ` + `>/dev/null`, so the first command emitted `hi` and the stdout
            # discard was never seen — `$(echo hi &>/dev/null; echo resolve)` folded `hi`
            # and read GREEN while bash passed `resolve`. `&>`/`&>>` redirect BOTH streams
            # in one operator; only a BARE `&` (and `&&`) separates commands.
            cur.append(ch)
        elif ch in ";|&\n" and not (keep_pipes and ch == "|" and not body.startswith("||", i)):
            parts.append("".join(cur))
            cur = []
            if i + 1 < len(body) and body[i + 1] == ch:
                i += 1                          # `&&` / `||` are one separator
        else:
            cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return parts


def _pipeline_stages(stmt: str) -> list[str]:
    """Split ONE statement into its pipeline stages at UNQUOTED single `|` (not `||`).

    ⛔ A PIPELINE'S OUTPUT IS ITS LAST STAGE'S STDOUT (#15023 review round 19, P1/A —
    MEASURED). `_split_commands` treated `a | b` as two SEQUENTIAL commands, so
    `_first_word_of` prepended the FIRST stage's word — the one whose output goes into the
    pipe, not into the substitution — and `$(echo hi | cat >/dev/null; echo resolve)` folded
    `hi`, occupying the verb position and hiding the live `echo resolve`. The pin read GREEN
    while a recording stub received `ARG1=[resolve]`, and the whole family was invisible to
    the full suite: `| awk 1 >/dev/null`, `| sed -n 1p >/dev/null`, `| grep -q .`.
    """
    stages: list[str] = []
    cur: list[str] = []
    quote = None
    i = 0
    while i < len(stmt):
        ch = stmt[i]
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif ch == "\\":
            cur.append(ch)
            if i + 1 < len(stmt):
                i += 1
                cur.append(stmt[i])
        elif ch == "|" and not stmt.startswith("||", i) and not (i and stmt[i - 1] == "|"):
            stages.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    stages.append("".join(cur))
    return [s for s in stages if s.strip()] or [""]


def _stdout_redirected(cmd: str) -> bool:
    """True when `cmd` sends fd 1 somewhere other than the substitution's pipe.

    ⛔ A COMMAND WHOSE STDOUT IS REDIRECTED EMITS NOTHING, AND FOLDING ITS ARGUMENT IS A
    FALSE PASS (#15023 review round 16, P1 — MEASURED). `_first_word_of` skipped a redirect
    only when the redirect ITSELF was the emitted word, so the redirect could sit in the
    ARGUMENT position and go unseen:

        $(echo hi >/dev/null; echo resolve)      ->  fold "hi"     · bash passes `resolve`
        $(echo found >&2; echo resolve)          ->  fold "found"  · bash passes `resolve`
        $(printf hi >/dev/null; echo resolve)    ->  fold "hi"     · bash passes `resolve`

    Every one read GREEN on the pin while a recording stub received `ARG1=[resolve]`. The
    `>&2` member is the ordinary "diagnostic to stderr, then do the thing" idiom, i.e.
    reachable by an ordinary edit rather than a deliberately constructed spelling — which is
    why this is closed rather than declared.

    Quote-aware, because `echo "a > b"` emits that text: the `>` there is not a redirect.
    Only fd 1 counts, and "fd 1" is decided by the OPERATOR, not by the `>` alone: the digit
    run before it (`1`, `01`, `001`; but `0`/`00` is fd 0 and `10` is fd 10), `<>` which is
    fd 0 read/write, `{fd}>` which allocates a run-time descriptor >= 10, `>>` which is one
    operator rather than two `>`s, and — for `>&` — the TARGET, since `>&1` duplicates fd 1
    onto itself (a no-op) while `>&2` diverts and `>&-` closes. Treating any of those as a
    diversion would fold nothing and manufacture a false BLOCK on
    `$(echo resolve 2>/dev/null)`, which bash really emits; missing them is the false PASS
    this helper exists to stop. A 30-operator matrix was diffed against bash (does the
    command's stdout get CAPTURED?) with 0 disagreements.
    """
    quote = None
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        # `&>` / `&>>` redirect BOTH streams, so stdout leaves the pipe too.
        if ch == "&" and cmd.startswith("&>", i):
            return True
        if ch == ">":
            # ⛔ `<>` IS NOT A STDOUT REDIRECT (#15023 review round 17, P1 — MEASURED). It
            # opens fd 0 for read/write, so `echo resolve <>/dev/null` still writes `resolve`
            # into the substitution (stub: `ARG1=[resolve]`). Its `>` is the SECOND HALF of
            # the operator; reading it as a bare redirect skipped the command and folded a
            # LATER word into the verb position — which was a REGRESSION against the parent
            # head, so the fd test is not allowed to be the only guard.
            if i > 0 and cmd[i - 1] == "<":
                i += 1
                continue
            # ⛔ `{fd}>` ALLOCATES A DESCRIPTOR >= 10, DECIDED AT RUN TIME (#15023 review
            # round 17, P1 — MEASURED): `echo resolve {fd}>/dev/null` writes `resolve` into
            # the pipe (`ARG1=[resolve]`), so this is never fd 1. The `}` immediately before
            # the operator is what identifies the form.
            if i > 0 and cmd[i - 1] == "}":
                i += 1
                continue
            # The fd number, if written, sits immediately before the operator.
            j = i - 1
            while j >= 0 and cmd[j].isdigit():
                j -= 1
            digits = cmd[j + 1:i]
            # ⛔ THE OPERATOR IS ONE TOKEN AND MUST BE CONSUMED AS ONE (#15023 review round
            # 18, P1 — MEASURED). `>>`, `>&` and `>|` are two-character operators; advancing
            # by ONE put the scan on the operator's SECOND `>`, where the preceding character
            # is `>` (not a digit) so the run looked BARE — and `echo resolve 2>>/dev/null`
            # returned True while bash keeps fd 1 in the pipe (`o=$(…)` captures `resolve`).
            # Six disagreements with bash, all from this one mis-slice, and `2>>` is the
            # ordinary "append stderr to a log" idiom.
            if cmd.startswith(">>", i):
                op, adv = ">>", 2
            elif cmd.startswith(">&", i):
                op, adv = ">&", 2
            elif cmd.startswith(">|", i):
                op, adv = ">|", 2
            else:
                op, adv = ">", 1
            # ⛔ LEADING ZEROS ARE STILL fd 1 (#15023 review round 17, P2 — MEASURED):
            # `echo resolve 01>/dev/null` sends stdout to the file, so `01` is descriptor 1.
            # But `00` is fd 0 and `10` is fd 10, so the zeros are STRIPPED rather than the
            # run matched to a literal `"1"`.
            if digits != "" and digits.lstrip("0") != "1":
                i += adv                       # a `N>…` that is not fd 1: stdout stays in
                continue
            if op == ">&":
                # ⛔ THE TARGET OF `>&` IS WHAT DECIDES, NOT THE `>` (#15023 review round 18,
                # P1 — MEASURED). `echo resolve >&1` duplicates fd 1 ONTO ITSELF — a no-op —
                # so bash still captures `resolve` (`o=$(…)` -> `resolve`), and returning
                # True here skipped the command and folded a later word into the verb slot.
                # `>&2` / `>&3` really do divert stdout, and `>&-` CLOSES it (nothing is
                # captured), so only a target that IS fd 1 leaves the pipe intact.
                t = i + 2
                while t < len(cmd) and cmd[t] in " \t":
                    t += 1
                k = t
                while k < len(cmd) and (cmd[k].isdigit() or cmd[k] == "-"):
                    k += 1
                target = cmd[t:k]
                if target != "" and target.lstrip("0") == "1":
                    i = k                      # `>&1`, `1>&1`, `01>&1`: stdout unchanged
                    continue
                return True                    # `>&2`, `>&3`, `>&-` (closed)
            return True                        # `>`, `>>`, `>|` to a file -- fd 1 leaves
        i += 1
    return False


#: A stdin redirect turns `cat` into a copy of SOMETHING ELSE (or of nothing), so it is not a
#: pass-through — `cat </dev/null` reads EOF and prints nothing.
_STDIN_SOURCE_RE = re.compile(r"^0*(?:<<<|<<|<>|<)(?!&0(?![0-9]))")


def _stdin_takes_a_source(cmd: str) -> bool:
    """Does `cmd` redirect its own STDIN (other than duplicating fd 0 onto itself)?"""
    for _tok in _split_args(cmd):
        if _tok[:1] in "'\"":               # a quoted `<` is text, not an operator
            continue
        if _STDIN_SOURCE_RE.match(_unquoted(_tok)):
            return True
    return False


def _pass_through(stage: str) -> bool:
    """Is `stage` an operand-less `cat` with BOTH descriptors intact — the one stage a walk may cross?

    ⛔ THE FALLBACK IS A CHAIN WALK, NOT A LIST WALK (#15023 review round 20, P1/A —
    MEASURED). `$(echo hi | cat >/dev/null | cat; echo resolve)` was GREEN on the pin while
    bash handed the substrate `ARG1=[resolve]`: the fallback collected EVERY earlier stage and
    `continue`d over the discarded middle one, so it reached `echo hi` and put `hi` in the verb
    slot — deleting the live `echo resolve` behind it. A stage's output reaches the substitution
    only if every stage to its RIGHT is this kind of pass-through, so the walk STOPS at the
    first stage that is not. Sixteen further shapes reproduced under the same root cause
    (`| head -1 >/dev/null | cat`, `| true | cat`, `| grep -q . | cat`, `| cat /dev/null | cat`,
    `| cat &>/dev/null | cat`, …).

    ⛔ AND STDIN IS THE OTHER HALF (#15023 review round 21, P1/A — MEASURED). `_pass_through`
    asked about fd 1 only, so `cat </dev/null` was admitted as a pass-through: the walk reached
    `echo hi`, put `hi` in verb position and the live `echo resolve` behind it went unseen. Six
    spellings were GREEN with a recording stub holding `[resolve]`: `<`, `0<`, `< ` (spaced),
    `<&-`, `<>`, and the same as a TAIL (`$(echo hi | cat </dev/null; echo resolve)`). A `cat`
    whose INPUT is redirected is not a pass-through — it copies something else (or nothing).
    """
    if _stdout_redirected(stage) or _stdin_takes_a_source(stage):
        return False
    _words = _strip_redirect_tokens(_split_args(stage))
    if len(_words) != 1:
        return False
    return _unquoted(_words[0]).rsplit("/", 1)[-1] == "cat"


#: A stage that CONSUMES its input and prints none of it. Falling back to an earlier stage's
#: word for one of these puts a word in verb position that bash never passes — which is exactly
#: how round 19 hid a later live `echo resolve` (`$(printf %s hi | grep -q .; echo resolve)`).
#: Every OTHER unmodelled tail is assumed to FORWARD. ⛔ THAT IS AN ASSUMPTION, NOT A FACT, and
#: the first cut of this comment stated it as one (#15023 review round 23, P1/A — MEASURED): a
#: pattern `grep` that matches NOTHING, `sed 1d`, `head -0`, `tail -n +N` and `awk '{exit}'`
#: all emit nothing, so the fallback to an earlier stage's word puts a word in verb position
#: bash never passes — and a live `echo resolve` behind them goes unseen:
#:
#:     $(echo hi | sed 1d; echo resolve)        pin GREEN · bash $1 = resolve
#:     $(echo hi | grep resolve; echo resolve)  pin GREEN · bash $1 = resolve
#:     $(echo hi | head -0; echo resolve)       pin GREEN · bash $1 = resolve
#:     $(echo hi | awk '{exit}'; echo resolve)  pin GREEN · bash $1 = resolve
#:     $(echo hi | tail -n +99; echo resolve)   pin GREEN · bash $1 = resolve
#:
#: `sed 1d` and `tail -n +N` are ordinary idioms. Telling a filter that FORWARDS from one that
#: emits nothing needs data flow — whether the filter MATCHED — which is the scope increase this
#: file declines elsewhere. So the class is DECLARED at that measured width in
#: `_expand_bindings`' residual list rather than claimed closed, and the fail-closed direction
#: still holds for the enumerated consumers.
_DISCARDING_STAGES = frozenset({"true", ":", "logger"})


def _stage_discards_its_input(stage: str) -> bool:
    """Does this stage read its input and print NONE of the input? (`grep -q`, `true`, `cat </x`)"""
    _words = _strip_redirect_tokens(_split_args(stage))
    if not _words:
        return False
    _name = _unquoted(_words[0]).rsplit("/", 1)[-1]
    if _name in _DISCARDING_STAGES:
        return True
    if _name == "grep":
        _i = 0
        while _i < len(_words):
            _w = _unquoted(_words[_i])
            if _w in ("-q", "--quiet", "--silent", "-c", "--count", "-l", "--files-with-matches"):
                return True
            if _w == "--":
                return False
            _i += 1
    if _name != "cat":
        return False
    # ⛔ `cat /dev/null`, `cat file`: it prints the FILE, not what the pipe handed it, so the
    # earlier stage's word is NOT reachable through it (#15023 review round 21 — MEASURED:
    # `$(echo hi | cat /dev/null | cat; echo resolve)` passes `resolve` to bash).
    # ⛔ BUT `-`, `--`, `/dev/stdin` AND ITS OWN OPTION CLUSTER ALL MEAN STDIN (#15023 review
    # round 22, P1/A — MEASURED, and this is the rule's OWN bullet about "operand-less"). The
    # first cut treated ANY operand as a file, so `cat -` was classified a DISCARD and
    # `$(echo resolve | cat -)` read GREEN while a recording stub received `ARG1=[resolve]` —
    # eight spellings (`-`, `--`, `-u`, `-s`, `-v`, `-n`, `/dev/stdin`, `- /dev/null`). A `cat`
    # reads STDIN unless it has a real FILE operand and no stdin operand.
    _ops = [_unquoted(_w) for _w in _words[1:]]
    if any(_o in ("-", "/dev/stdin") for _o in _ops):
        return False
    _files = [_o for _o in _ops if not _o.startswith("-")]
    return bool(_files)


def _first_word_of(body: str, env: dict[str, str] | None = None) -> str | None:
    """The first word any command in `body` emits that bash would actually pass on.

    ⛔ WALKING ONLY THE FIRST COMMAND LEFT THE VERB HIDDEN (#15023 review, P1 — MEASURED).
    A leading side-effect command emits nothing — `$(cd /tmp && echo resolve)`,
    `$(true; echo resolve)`, `$(: ; echo resolve)` — so prepending ITS word prepended
    nothing, the captured token stayed `$(cd`, and the pin read GREEN on a live red-arm
    resolve. Commands are therefore walked until one yields a usable word.

    Redirections are skipped too, in BOTH positions: a redirection that lands in the emitted
    word (`$(echo >/dev/null)`) and one that lands in the ARGUMENT list
    (`$(echo hi >/dev/null)`). The second is the case this docstring used to CLAIM was
    covered while the code did not cover it — see `_stdout_redirected`, which decides it
    from the command's own fd-1 redirect rather than from the word it happens to return.
    """
    for stmt in _split_commands(body, keep_pipes=True):
        # ⛔ A STATEMENT'S WORD IS ITS LAST STAGE'S, AND A REDIRECTED LAST STAGE EMITS NOTHING
        # (#15023 review round 19, P1/A — MEASURED). The stages of `a | b` are not sequential
        # commands: bash captures the LAST stage's stdout, so when that stage is redirected the
        # whole pipeline contributes nothing and the live `echo resolve` behind it is the verb.
        # Earlier stages are still consulted as a FALLBACK when the last is undecidable, which
        # is what keeps `$(echo resolve | cat)` RED.
        _stages = _pipeline_stages(stmt)
        if _stdout_redirected(_stages[-1]):
            continue
        # ⛔ THE DECIDING STAGE IS FOUND BY WALKING THE CHAIN, NOT BY SKIPPING HITS (#15023
        # review round 20, P1/A — MEASURED). Only an operand-less `cat` passes its input
        # through untouched, so only `cat` may be stepped over; the first stage that is not a
        # pass-through is the one whose output the substitution captures. `$(echo resolve |
        # cat)` therefore still decides from `echo resolve`, while
        # `$(echo hi | cat >/dev/null | cat; echo resolve)` stops at the discarded middle stage
        # (which emits nothing) and lets the LIVE `echo resolve` after it decide the verb.
        _d = len(_stages) - 1
        while _d > 0 and _pass_through(_stages[_d]):
            _d -= 1
        # ⛔ A KNOWN DISCARD STOPS THE STATEMENT; ANY OTHER UNMODELLED TAIL IS ASSUMED TO
        # FORWARD (#15023 review round 23 — the assumption is DECLARED, not proven: see
        # `_DISCARDING_STAGES`).
        # (#15023 review round 21, P1/A — MEASURED). The round-20 walk abandoned the statement
        # whenever the deciding stage produced no modelled word, so a FORWARDING filter hid the
        # verb: `$(echo resolve | tee)`, `| tee /dev/null`, `| head -1`, `| grep resolve`,
        # `$(printf resolve | awk 1)` were all GREEN while a recording stub received
        # `ARG1=[resolve]` (`$(… | head -1)` is how an ordinary edit takes a first line, not a
        # constructed obfuscation). The distinction is real and one predicate wide: a DISCARD
        # (`grep -q`, `logger`, `true`, `:`) prints none of its input, so falling back to an
        # earlier word would put a word in verb position bash never passes — the round-19
        # defect. Everything else forwards something derived from its input, so the earlier
        # stages' words stay candidates. Over-blocking is the acceptable direction here; a
        # false PASS in this gate is not.
        if _stdout_redirected(_stages[_d]):
            # The pipeline's own output leaves for a file, so the whole statement emits
            # nothing and a LATER statement decides the verb.
            continue
        # ⛔ AN EMITTER EMITS REGARDLESS OF ITS STDIN (#15023 review round 21 — MEASURED):
        # `$(echo resolve <>/dev/null)` still prints `resolve`, so a stdin redirect only means
        # "copies something else" for a stage whose word cannot be modelled. The graded row
        # `$(echo resolve <>/dev/null; echo x)` caught the first cut of this, which treated the
        # redirect alone as a discard and turned that row GREEN.
        if _emitted_word(_stages[_d], env) is None and (
            _stage_discards_its_input(_stages[_d]) or _stdin_takes_a_source(_stages[_d])
        ):
            continue
        _candidates = [_stages[_d], *reversed(_stages[:_d])]
        for cmd in _candidates:
            # ⛔ A STAGE THAT REDIRECTS ITS OWN STDOUT CONTRIBUTES NOTHING (#15023 review
            # round 16, P1 — MEASURED). Checked BEFORE the emitter, because `_emitted_word`
            # answers "which word would this command print", and the answer does not matter
            # when the output never reaches the substitution.
            if _stdout_redirected(cmd):
                continue
            # ⛔ THE BINDINGS MUST BE FORWARDED (#15023 review, P1 — MEASURED at
            # `c5f70841a7c64`). `env` was accepted here and never used, so this fallback
            # classified the emitter WITHOUT the step's bindings: `$(echo "$v"; echo hi)`
            # discarded `echo "$v"` as "a possible option" and prepended `hi` — a word from
            # a LATER command — while bash really passed `resolve` as `$1`.
            word = _emitted_word(cmd, env)
            if word is None:
                continue
            bare = _unquoted(word)
            # ⛔ A REDIRECT TOKEN IS NOT A WORD BASH PASSES, WHATEVER ITS FD (#15023 review
            # round 18, P1 — MEASURED). The guard was `bare[:1] in "<>"`, so `2>/dev/null`
            # and `2>&1` — which `_emitted_word` used to return as the emitted word — went
            # through and occupied verb position.
            if bare == "" or _REDIRECT_OP_RE.match(bare):
                continue
            return word
    return None


def _fold_substitutions(text: str, env: dict[str, str] | None = None) -> str:
    """Replace each decidable command substitution with the word it would emit.

    ⛔ THE REPLACEMENT IS ADDITIVE WHEN THE BODY IS NOT A SINGLE COMMAND (#15023 review,
    P1 — MEASURED, and a REGRESSION the first cut of this guard introduced). Replacing a
    multi-command span with one word DELETES the rest of it, so
    `x=$(echo hi; …auto-file-issue.sh resolve …)` lost the live resolve; leaving it wholly
    unfolded hides the verb behind `$(`, so `$(echo resolve; echo x)` read GREEN. Both
    directions are now covered: the first usable emitted word is PREPENDED and the original
    span is kept, so nothing is deleted and the verb position sees what bash will dispatch.

    Declared residual — TWO members, because they are NOT the same kind of limit
    (#15023 review, P3 — the earlier sentence presented an avoidable lexical gap as an
    unavoidable decidability one):

    (i) genuinely undecidable without executing the body — `$(cd /tmp; cat file)`,
        `$(cat …)`, `$(myfn)`: the verb is the body's OUTPUT, which this lexical reader
        does not have. Declared, not claimed closed.

    A body whose emitter sits behind a PREFIX WORD or GROUP OPENER is NOT in this list any
    more — `$(command echo resolve)`, `$( { echo resolve; } )`, `$(x=1 echo resolve)`,
    `$(if true; then echo resolve; fi)`, `$(/bin/echo resolve)`, `$(env FOO=1 echo resolve)`,
    `$(time -p echo resolve)` are all decidable from the text, so `_strip_prefix_words` reads
    them and they are graded.

    (ii) UNDECIDABLE WITHOUT A GRAMMAR, and declared rather than claimed closed: a `)` that
    closes a `case` PATTERN is not the substitution's close — `$(case x in x) echo resolve;;
    esac)` hands the substrate `resolve`, but this span walker closes at that `)`, sees a body
    with no emitter, and leaves it unfolded, so the token after the path is `$(case` and
    nothing matches (MEASURED, `#15023` review). Tracking `case`/`esac` is the fix; until
    then this is a known gap. Likewise `nice -n 10 echo resolve`, where the option carries a
    separate argument.
    """
    # ⛔ `` `cmd` `` IS `$(cmd)` TO BASH — normalise the SPELLING so ONE decider serves
    # both (#15023 review — MEASURED: folding only the modern spelling left a backtick close
    # GREEN on the real step, through BOTH the binding and the command-position routes).
    text = _BACKTICK_SUBST_RE.sub(lambda m: "$(" + m.group(1) + ")", text)
    out: list[str] = []
    last = 0
    for start, end, body in _substitution_spans(text):
        out.append(text[last:start])
        word = _emitted_word(body, env)
        if word is not None:
            out.append(word)
        elif not _body_is_single_command(body):
            first = _first_word_of(body, env)
            out.append((first + " " + text[start:end]) if first is not None
                       else text[start:end])
        else:
            out.append(text[start:end])
        last = end
    out.append(text[last:])
    return "".join(out)


def _collect_bindings(norm: str, env: dict[str, str]) -> None:
    """Record the SIMPLE literal bindings on one logical line into ``env``.

    ⛔ THIS CLOSES A DECLARED RESIDUAL, IT DOES NOT RE-OPEN ONE (#15023). #15022 closed
    every spelling written with literal characters and DECLARED the remaining class here:
    *"a verb or path held in a VARIABLE needs dataflow analysis, which is #15023's scope"*
    (`_is_ledger_resolve`). The gap was live, not theoretical — MEASURED against
    `origin/main` AND against this branch's own library-route cut: a `verb_probe=resolve`
    binding followed by `bash .github/scripts/auto-file-issue.sh "$verb_probe"` in the RED
    arm left the whole pin GREEN (40 passed, then 52) while the substrate really resolved
    the ledger on the reading that says the drift is real. That is the #2140 hazard this
    file exists to refuse, arriving through the one spelling class it declared out of scope.

    What is modelled: `NAME=<literal>`, `NAME="<literal>"`, `NAME=<known ref>` chains, and
    `NAME=$(echo <literal…>)`. See `_expand_bindings`'s docstring for the binding
    mechanisms that are NOT modelled — the list there is the honest boundary.

    ⛔ WHOLE-LINE COMMENTS BIND NOTHING, BUT A TRAILING COMMENT DOES (#15023 review, P3 —
    MEASURED). `#` only starts a comment at the START of a command word, so a whole `#`
    line is not shell — but `echo hi   # v=resolve` really does end the command, and the
    text after `#` is inert. This scan still reads it and binds `v`, which OVER-blocks
    (category B). That is the deliberate direction: a false BLOCK is tolerable here, a
    false PASS in a gate is not.
    """
    if norm.startswith("#"):
        return
    # ⛔ FOLD SUBSTITUTIONS BEFORE PARSING ASSIGNMENTS (#15023 review, P2 — MEASURED).
    # `v=$(echo resolve)` otherwise binds `$(echo resolve)` as a value, and the fold that
    # would reduce it runs LATER on the CALL line — by which time the env value has already
    # been inserted as text and is never re-folded (`_expand_bindings` now re-folds, but the
    # value width was the other half of the same bug). Both halves are closed.
    norm = _fold_substitutions(norm, env)
    for m in _ASSIGNMENT_RE.finditer(norm):
        # ⛔ THE NAMEREF ARM (#15023 review round 23, P2/A — MEASURED). `declare -n ref=v`
        # is not a binding of `ref` to the text `v`: bash binds the NAME and dereferences it
        # at expansion, so `"$ref"` passes `$v`'s value. Binding the target's CURRENT value
        # is what the fold would have produced, and it is the only decidable reading — the
        # alternative (leaving `$v` as literal text) is exactly the wrong value that shipped
        # a false PASS. An unbound target stays a `$target` token, which matches nothing.
        if m.group("nref"):
            # ⛔ A NAMEREF DEREFERENCES AT **EXPANSION**, NOT AT DECLARATION (#15023 review
            # round 24, P2/A — MEASURED). Round 23 bound the target's value AS IT STOOD when
            # the declaration ran, which is wrong for the rebind-after-declaration shape and
            # reopened it in DECIDED form — the exact defect that round was fixing:
            #
            #     v=file; declare -n ref=v; v=resolve
            #     bash …/auto-file-issue.sh "$ref" --title t
            #         -> scan GREEN (ref pinned to `file`), bash ARG1=[resolve], rc=0
            #
            # Storing the UNRESOLVED reference `${target}` instead makes the fold dereference
            # it against the bindings that hold WHEN THE LINE RUNS — `_expand_bindings` is a
            # fixpoint that re-runs `_VAR_REF_RE` after each substitution, so `${v}` picked up
            # here is replaced by whatever `v` is at the call. That is bash's own rule, and an
            # unbound target keeps the literal `${target}` token, which matches nothing (the
            # declared unresolved-reference class — bash never reaches the call under `set -u`).
            _target = m.group("nref_target")
            env[m.group("nref")] = "${" + _target + "}"
            continue
        name = m.group("name") or m.group("name2")
        value = m.group("value") if m.group("name") else m.group("value2")
        append = (m.group("append") if m.group("name") else m.group("append2"))
        if name and value is not None:
            # ⛔ FLATTEN THE VALUE EXACTLY AS `_is_ledger_resolve` FLATTENS THE CALL LINE
            # (#15023). Collecting `w="$v"` WITH its quotes left a `"` glued to the token
            # after expansion, so the chain `v=resolve` + `w="$v"` + `"$w"` read GREEN
            # while bash resolves the ledger — MEASURED, and the row that caught it is in
            # `test_the_red_arm_scan_is_graded_on_crafted_inputs`. Interior spaces are
            # KEPT (`v=" resolve"`), because bash's word splitting turns them into a
            # separate word the substrate still reads as `$1`.
            # ⛔ AND THE VALUE IS FLATTENED WITH THE BINDINGS IN HAND (#15023 review round
            # 12, P1 — MEASURED). Flattening with NO `env` stripped the QUOTES before the
            # expansion, so `v=reso; v="$v"lve` glued the reference to the letters that
            # follow it and stored the single unresolved name `$vlve`, which matches
            # nothing — while bash stores `resolve` and hands it to the substrate (recording
            # stub: `resolve --title t`). Its braced twin `v="${v}lve"` was already RED, so
            # the pair disagreed only on the spelling. This is `_flatten`'s own ordering
            # rule (substitute on the text that still has its quotes, THEN flatten) applied
            # at the one call site that flattens a stored VALUE.
            _flat_value = _flatten(value, env)
            # ⛔ RESOLVE AGAINST WHAT IS ALREADY KNOWN, AT STORE TIME (#15023 review
            # cycle 2, P2 — MEASURED). Storing the value RAW left two live holes:
            #
            #   route=af_; route="${route}resolve"; "$route" …    → GREEN
            #   cmd=af_; cmd+="resolve"; "$cmd" …                 → GREEN
            #
            # (both are ordinary bash and both close the ledger). The first is
            # SELF-REFERENTIAL, so a bounded expansion on the CALL line can never converge;
            # the second is an APPEND, which `_ASSIGNMENT_RE` did not match at all. Doing
            # the work once, here, is the fix for both: a value is resolved against the
            # bindings that exist when it is assigned — and `+=` concatenates instead of
            # overwriting. ⚠️ ONE EDGE THIS DOES **NOT** MATCH BASH ON, declared rather than
            # claimed: a FORWARD reference (`a="$b"` before `b=…`) keeps `$b` in the stored
            # value, so the later binding resolves it at call time and the line reds.
            # ⛔ BASH DOES NOT PASS THE EMPTY STRING HERE — IT **ABORTS** (#15023 review round
            # 22, P3/B — MEASURED; rounds 14/16/18 corrected this same omission for the
            # ambient-`env:` entries). The step runs `set -u` and never turns it off, so
            # `bash -euc 'a="$b"; b=resolve; echo "$a"'` prints `b: unbound variable` and
            # exits 1 — the substrate is never called. Under `set +u` the old "empty string"
            # reading reproduces, which is the only world where the pin's RED would be wrong.
            # The item is still a CORRECT over-block (RED while bash resolves nothing on that
            # line), and it is named in `_expand_bindings`' list; it is NOT what bash does, so
            # the sentence above no longer says it is.
            # `+=` concatenates instead of overwriting.
            if append:
                _flat_value = env.get(name, "") + _flat_value
            env[name] = _expand_bindings(_flat_value, env)


def _expand_bindings(flat: str, env: dict[str, str]) -> str:
    """Substitute the bindings this scan resolved, plus decidable command substitutions.

    Transitive on purpose: `v=resolve` + `w="$v"` + `bash … "$w"` is one resolve to bash,
    and a depth-1 expansion would read it GREEN. The bound is small because the step's real
    chains are one or two links; a cycle simply stops substituting.

    ⛔ THE FOLD RUNS INSIDE THE LOOP (#15023 review, P2 — MEASURED). It used to run ONCE,
    before the variable pass, so a substitution that ARRIVED through a binding
    (`v=$(echo resolve)`, then `"$v"`) was inserted as raw text and never folded — the
    intersection of the two classes this change claims to close read GREEN.

    **Modelled:** `NAME=<literal>` / `NAME="<literal>"`, chains of those, `${NAME:-literal}`,
    `${NAME:=literal}`, `${NAME=literal}` (the LAST TWO assign, `:-` does not), the
    `+`/`?` operators `${NAME+word}` / `${NAME:+word}` / `${NAME:?word}` (an ALTERNATE and a
    MESSAGE — neither carries the value the step's argument does), and
    `$(echo <literal…>)` / `$(printf '%s' <literal…>)` — plus the
    `` `echo …` `` / `` `printf '%s' …` `` spelling of either, which bash treats as the same
    command substitution (see `_BACKTICK_SUBST_RE`).

    **NOT modelled — declared, not implied covered** (each MEASURED GREEN on the RED arm,
    so none of them is a guess): `read -r v <<< resolve`, `printf -v v resolve`, arrays and
    `${a[0]}`, `set -- resolve` with `"$1"`, a `for v in resolve` loop variable, a helper
    that forwards its own arguments (`"$@"`) or reads a step-level binding, and a verb
    that arrives from the workflow's ambient `env:` rather than from a binding in the step.
    ⛔ AND A HERE-STRING FEEDING AN UNMODELLED COMMAND (#15023 review round 19, P2/A —
    MEASURED): `bash …/auto-file-issue.sh "$(cat <<< resolve)" --title t` hands the substrate
    `resolve` while this reader leaves the span unfolded, because `cat` is not an emitter and
    the verb it passes is the here-string's own text. Closing it needs a general here-string
    emitter, which is the same scope increase this list already declines, so it is DECLARED.
    ⛔ AND **BRACE EXPANSION** IS ITS OWN CHANNEL (#15023 review round 18, P2/A — MEASURED):
    `bash …/auto-file-issue.sh {resolve,} --title t` makes bash expand the word to `resolve`
    (plus an empty word that `set --` drops) so the substrate receives `resolve` as `$1`, and
    the pin reads GREEN — the file named no brace-expansion member at all. Expanding `{a,b}`
    is word-level work this lexical reader does not do, so it is DECLARED here rather than
    silently carried; a verdict built on `_expand_bindings` alone would have read this as
    covered.
    ⛔ AND **PATHNAME (GLOB) EXPANSION** OF THE PATH WORD IS THE SAME CLASS (#15023 review
    round 22, P2/A — MEASURED): `bash …/auto-file-issue.s? resolve --title t` hands the
    substrate `resolve` (recording stub `ARGV: [resolve] [--title] [t]`) while this reader
    matches NO substrate call at all, because the path word is not the literal basename.
    `auto-file-issue.[s]h` and `auto-file-issue.?h` are live for the same reason. Deciding it
    needs the DIRECTORY's contents — a lexical reader of the step's lines does not read the
    filesystem — so it is DECLARED here and graded GREEN beside `{resolve,}` in
    (m2h-declared), not left implied covered by the "literal characters" sentence above.
    ⛔ AND AN **UNBOUND** NAME GLUED TO THE LITERAL VERB (#15023 review cycle 12, P2/A —
    MEASURED **with `set +u`**, and round 14 corrected that label). Under bash without
    nounset, an unset parameter expands to the EMPTY string, so the two words below are
    `resolve` to bash, while this scan leaves `$name` literal, gets one token that matches
    nothing, and reads GREEN:

        bash … "${x_unset}resolve" --title x    ->  STUB GOT: resolve --title x   ·  GREEN
        bash … "resolve${x_unset}" --title x    ->  STUB GOT: resolve --title x   ·  GREEN
        x=; bash … "${x}resolve" --title x      ->  STUB GOT: resolve --title x   ·  RED

    ⛔ UNDER THIS STEP THE FIRST TWO ARE **NOT** LIVE — `consent-key-drift.yml` runs
    `set -u` (:180) and never turns it off, so the substitution ABORTS (`x_unset: unbound
    variable`), and MEASURED the substrate is still CALLED with no verb
    (`STUB GOT: [--title] [x]`) and the step exits 0 — it does NOT die loud-red (#15023
    review round 16, P3). The original measurement omitted `set -u`, so the paragraph stated
    the opposite of what this artifact does; it is corrected here rather than deleted,
    because the scan-level hole is real for any step without nounset and the declaration's
    WIDTH is what a reader needs. The third line is the contrast that makes the width exact: the BOUND-EMPTY
    spelling is already RED (the ordering fix closed it).
    ⛔ AND THE SAME TWO SPELLINGS INSIDE A **BINDING VALUE** (#15023 review round 13, P3/A —
    MEASURED, so the width above is not read as call-site-only):

        b_probe=resolve$ghost_probe; bash … "$b_probe" --title t     ->  STUB GOT: resolve  ·  GREEN
        b_probe=resolve${ghost_probe}; bash … "$b_probe" --title t   ->  STUB GOT: resolve  ·  GREEN

    (measured with `set +u`, for the reason given above — under this step's nounset both
    abort before the substrate is reached.) bash expands the unset name to nothing and the
    literal prefix IS the word. Declared for
    the same reason as above, and it is the residual of the fix on the line before it: the
    binding-value glue (`b="$a"lve`) IS closed, the unbound one is not.
    ⛔ AND AN ESCAPE DECODED BY THE CONSUMING COMMAND (#15023 review cycle 10, P2 —
    MEASURED, three spellings). `$'…'`-quoted escapes ARE decoded by `_decode_ansi_c`,
    because that is a property of the WORD SPELLING alone; an escape that only the
    CONSUMER decodes is not, because it depends on that command's own option and format
    state. All three read GREEN while bash hands the substrate `resolve` (ground truth: a
    recording stub substituted for the substrate, run under `bash -ec`):

        $(printf 'resolve\\n')      -> STUB GOT: resolve   ·  GREEN: printf decodes its FORMAT
        $(printf '%b' 'resolve\\n') -> STUB GOT: resolve   ·  GREEN: `%b` decodes the operand
        $(echo -e 'resolve\\n')     -> STUB GOT: resolve   ·  GREEN: `-e` decodes the operand

    Why declared rather than decoded: `echo` decodes ONLY under `-e` (and `-E` turns it
    back off), `printf` decodes its FORMAT and `%b` operands but NOT `%s` operands, and a
    permissive `\\(.)` collapse would therefore fabricate words bash never emits. Decoding
    these needs per-command option state threaded into `_emitted_word` — the same
    grammar knowledge this lexical reader declares out of scope elsewhere — and the only
    spellings that exploit it are deliberately constructed, since a plain `printf resolve`
    and a plain `echo resolve` are already RED.

    ⛔ AND A FOURTH CONSUMER: `xargs` DECODES BACKSLASH ESCAPES TOO (#15023 review cycle 11,
    P3 — MEASURED). This paragraph enumerated three and named none of the others, which is
    the "declared narrower than the truth" defect it exists to avoid — the list is now the
    CONSUMER CLASS, not an enumeration that pretends to be complete.

        printf 're\\solve\\n' | xargs bash .github/scripts/auto-file-issue.sh
            -> STUB GOT: resolve   ·  GREEN on the pin

    ⛔ AND A SECOND, DIFFERENT `xargs` FACE — NOT AN ESCAPE (declared, #15023 review round 16,
    P3 — MEASURED): `xargs` can also supply the VERB itself, which the escape paragraph above
    does not describe at all. Both read GREEN while the recording stub received `ARG1=[resolve]`:

        echo resolve | xargs bash .github/scripts/auto-file-issue.sh   ->  STUB argc=1 ARG1=[resolve]
        printf '%s\\n' resolve | xargs bash …/auto-file-issue.sh       ->  STUB argc=1 ARG1=[resolve]

    Neither is an escape-decoding question: the verb arrives as ANOTHER PROCESS'S STDOUT, i.e.
    a pipe, and `_is_ledger_resolve` judges only `_SUBSTRATE_CALL_RE` matches on THIS line's
    text. Closing it means modelling a pipeline's data flow — the same scope increase as
    `set -- resolve` + `"$1"` below — so it is declared, and named separately because an
    enumeration that called this `xargs` case would read as though the escape member covered it.

    The general rule this class stands for: whenever a command's own option or format state
decides whether a backslash is decoded, this lexical reader does not model it — the
    escape must be DECLARED here, not assumed handled by the `$'…'` decoder.
    ⛔ AND PARAMETER-EXPANSION MODIFIERS (#15023 review cycle 4, P3 — MEASURED): `${v%pat}`,
    `${v:off:len}`, `${!name}` and the case modifiers (`${V,,}`, `${V^^}`) are matched by
    NEITHER `_VAR_REF_RE` nor `_PARAM_DEFAULT_RE`, so the whole expansion stays a literal
    token and the line matches nothing — measured GREEN on the RED arm for every one, on the
    real pin (`v=resolvex; … "${v%x}"` and `n=v; v=resolve; … "${!n}"` both read GREEN
    while bash closes the ledger).
    Each needs scope or execution knowledge this lexical scan does not have; folding them
    would mean guessing, and a fabricated reading in a gate is worse than a declared gap.

    ⛔ A SHAPE THAT READS GREEN AND IS NOT IN THE LIST ABOVE, because it is not a missing
    DECIDER but a limit of the LINE the decider runs on — MEASURED at this head, kept
    rather than silently implied covered:

        v=$(
          echo resolve
        )                           # a substitution SPLIT ACROSS LINES — this scan is
                                    # per LOGICAL line (`_step_logical_lines` joins
                                    # backslash-continuations only), so the body is unseen

    It is contrived next to the shapes this change exists for (a verb copy-pasted into a
    variable, a verb written as a substitution), and closing it means buffering a
    multi-line span into the line model. Declared, not fabricated: a gate that guesses is
    worse than one that states where it stops.

    ⛔ A BRACE GROUP IS NOT A COMMAND FOR `_split_commands`, SO THE GROUP'S OWN REDIRECT IS
    NEVER ATTRIBUTED TO IT (#15023 review round 18, P2/A — MEASURED, pre-existing):

        $( { echo hi; } >/dev/null; echo resolve)   ->  pin GREEN · stub: `ARG1=[resolve]`

    The prelude is split into `{ echo hi`, ` } >/dev/null`, ` echo resolve`, and the redirect
    belongs to the FRAGMENT that carries it, not to the group that owns it — so `echo hi`
    still folds `hi` into the verb slot, `resolve` is read as hi's argument, and the pin
    certifies GREEN. Closing it means tracking `{ … }` / `( … )` groups and propagating a
    redirect to the group's whole output, which is a third structural reader on top of the
    line model, the fold and the emitter. Declared rather than fabricated.

    ⛔ AND A NESTED SUBSTITUTION WHOSE OWN STDOUT IS DIVERTED, CONCATENATED WITH A LITERAL
    TAIL (#15023 review round 18, P3/A — MEASURED, pre-existing):

        $(echo "$(echo hi >/dev/null)resolve")       ->  pin GREEN · stub: `ARG1=[resolve]`

    The inner span folds to the empty string, `_first_word_of` finds no usable word and
    returns None, and the surviving literal REMAINDER `resolve` — which is the whole word
    bash passes, because bash concatenates the empty capture with the literal — is never
    re-read. `_substitution_spans` already walks this nesting with quote state; what is
    missing is a SECOND pass over the text left behind by a fold, which would have to
    re-enter the emitter to decide what the concatenation now says. Declared.

    ⛔ ONE MORE SPELLING OF THE SAME "THE FOLD IS TEXTUAL" LIMIT, MEASURED AT THIS HEAD
    (#15023 review cycle 11, P3/A — declared rather than left implied covered): a BACKTICK
    substitution NESTED INSIDE ANOTHER BACKTICK substitution. `_BACKTICK_SUBST_RE` matches
    from a fence to the NEXT fence, and bash's \\` escape inside the body is not honoured,
    so the innermost pair never normalises:

        bash .github/scripts/auto-file-issue.sh `echo \\`echo resolve\\``   ->  pin GREEN
        stub:  CMD=[resolve]                                            (bash closes the ledger)

    The modern spelling is handled — `$(echo "$(echo resolve)")` is RED, because
    `_substitution_spans` walks it with quote state and paren depth. Closing this one means
    the same walk over the backtick fence (escape-aware, innermost-first), which is a second
    span reader for a spelling nobody writes; the escape-free nesting and every other
    backtick shape this change exists for are RED. Declared at its real width.

    ⛔ THE REBIND/APPEND CLASS IS **NOT** IN THAT PARAGRAPH ANY MORE, and the difference is
    measured rather than tidied (`#15023` review cycle 2). `route_probe=af_` followed by
    `route_probe="${route_probe}resolve"` (self-referential, so no bounded expansion on
    the CALL line converges), `cmd_probe+=resolve`, and `V=resolve; env V="$V" bash …
    "$V"` all read GREEN while bash closed the ledger; each is RED now that
    `_collect_bindings` resolves a value against the bindings that exist WHEN IT RUNS.
    ⚠️ ONE EDGE THAT IS **NOT** BASH SEMANTICS, declared rather than claimed: a FORWARD
    reference (`a="$b"` written before `b=…`) keeps `$b` in the stored value, so the later
    binding resolves it at call time and the line reds, where bash passes the EMPTY string
    (MEASURED). It is listed below rather than described as bash behaviour.

    ⛔ THE OVER-BLOCKS THIS CREATES ARE DELIBERATE AND LISTED (#15023 review, P3 —
    RE-MEASURED at this head, because the list itself went stale and two earlier cuts
    disagreed on its LENGTH FOUR TIMES, so ⛔ NO NUMBER IS WRITTEN HERE ANY MORE. The entries
    below are the authority and each one is MEASURED RED while bash resolves nothing on that
    line; a prose total is a claim that nothing can red and it has been wrong every time it was
    written (EIGHT → NINE → TEN → ELEVEN → TWELVE → FOURTEEN, each time beside a list of a
    different length). `grep -c` on the list is the only honest way to count it:

        verb_probe=resolve; … \\$verb_probe …            # an ESCAPED reference is literal
        verb_probe=resolve; … "$verb_probe"             # … after an `unset verb_probe`
        echo hi   # verb_probe=resolve; …               # a TRAILING comment binds here
        a="$b"; b=…; … "$a"                         # a FORWARD reference — bash ABORTS here
                                                       # (`b: unbound variable`, rc=1) because
                                                       # the step runs `set -u`; the pin reds,
                                                       # which is a CORRECT over-block. Round
                                                       # 22 re-measured: this entry used to say
                                                       # "bash: empty", the `set +u` world
        echo "::warning::af_resolve did not close …"    # a quoted PROSE mention of a route
        verb_probe=resolve; bash -c '… "$verb_probe"'   # the INNER shell has no `verb_probe`
        $(printf "$ambient_fmt" resolve)              # an UNRESOLVED reference in the
                                                       # emitter's FORMAT position is treated
                                                       # as a format that carries a directive,
                                                       # so the operand is the folded word.
                                                       # MEASURED, and narrower than the
                                                       # previous wording claimed: with
                                                       # `ambient_fmt` UNBOUND bash runs
                                                       # `printf '' resolve`, emits NOTHING and
                                                       # passes `--title` as `$1` — the pin
                                                       # reds, so this IS the over-block.
        # ⛔ THE `echo` ARM IS AN OVER-BLOCK UNDER THIS STEP'S `set -u` — and the ground truth
        # below used to be wrong about WHY (#15023 review round 14, P2 — MEASURED; the header
        # here claimed the opposite of the paragraph it introduces until round 18 re-read it).
        # The paragraph used to say `$(echo "$ambient_opt" resolve)` with
        # `ambient_opt` UNBOUND passes `resolve` as `$1` (`STUB GOT: resolve --title x`).
        # It does NOT: the step runs `set -u` (`consent-key-drift.yml:180`) and never turns it
        # off, so the substitution SUBSSHELL ABORTS (stderr `ambient_opt: unbound variable`)
        # and MEASURED the substrate is still CALLED with NO VERB (`STUB GOT: [--title] [x]`)
        # and the step exits 0 — it does not die (#15023 review round 16, P3). Under
        # `set +u` the old measurement reproduces (`resolve --title x`), which is the only
        # world where the pin would be reding a live resolve. So: the pin RED here is a
        # false BLOCK under this step, it is the narrow category-B kind, and the conclusion
        # that only the `printf` arm over-blocks is INVERTED — `set -u` makes both arms red
        # lines bash does not resolve on.
        v_probe=resolve; … $(echo '$v_probe') …         # a SINGLE-QUOTED reference is literal
                                                       # to bash, but `_decided_word` strips the
                                                       # quotes and then expands the name.
                                                       # MEASURED: bash passes `$v_probe`, the
                                                       # pin folds it to `resolve` and reds.
                                                       # Distinct from the escaped form above:
                                                       # that one is caught by the scan's own
                                                       # escape handling, this one needs quote
                                                       # STATE in the classifier, which this
                                                       # reader does not track
        bash … "$'\x72esolve'"                         # `$'…'` inside DOUBLE quotes: bash does
                                                       # NOT apply ANSI-C quoting there, so the
                                                       # word is the literal `$'\x72esolve'` and
                                                       # nothing resolves — but `_decode_ansi_c`
                                                       # rewrites it anyway and the pin reds.
                                                       # MEASURED both ways with a recording
                                                       # stub: inside `"…"` bash passes
                                                       # `$'\x72esolve'` verbatim; bare it passes
                                                       # `resolve` (RED, correctly). This is the
                                                       # only channel here the DECODER
                                                       # manufactures (#15023 review cycle 12,
                                                       # P3/B — declared, not implied covered)
        v_probe=resolve; … '$v_probe'                   # a SINGLE-QUOTED reference in the VERB
                                                       # position: bash passes `$v_probe`
                                                       # literally, but `_flatten`'s
                                                       # quote-blind strip removes the quotes
                                                       # before the name is expanded, so the
                                                       # fold produces `resolve`. MEASURED
                                                       # (stub: `$1 = $v_probe`) — the direct-
                                                       # argument twin of the emitter channel
                                                       # above, through a different code path
                                                       # (#15023 review round 13, P3/B)
        v_probe="resolve extra"; … "$v_probe"        # a QUOTED binding value with an INTERIOR
                                                       # SPACE: bash passes ONE word,
                                                       # `resolve extra`, so the substrate's
                                                       # `$1` is not `resolve` and nothing is
                                                       # closed — but the fold keeps the
                                                       # interior space inside the token and
                                                       # reds. MEASURED: `ARG1=[resolve extra]`
                                                       # quoted vs `ARG1=[resolve]` UNQUOTED
                                                       # (`$v_probe`, which is correctly RED).
                                                       # The comment at `_collect_bindings`
                                                       # justifies keeping interior spaces for
                                                       # the UNQUOTED spelling only; this is its
                                                       # quoted twin (#15023 review round 14,
                                                       # P3/B — declared, not implied covered)
        V=resolve bash … "$V" --title t               # a COMMAND-PREFIX assignment: bash
                                                       # expands the CALLER's `"$V"` BEFORE
                                                       # the assignment applies to the
                                                       # command, so under `set -u` the word
                                                       # is UNBOUND and the step ABORTS
                                                       # (`V: unbound variable`, rc=1) — the
                                                       # substrate is never called. The pin
                                                       # folds it and reds. MEASURED (#15023
                                                       # review round 22, P3/B)
        echo v=resolve; … "$v" --title t              # `_ASSIGNMENT_RE` binds a `NAME=value`
                                                       # that is only an `echo` ARGUMENT, so
                                                       # the fold reds — while bash never
                                                       # assigns it and `set -u` ABORTS
                                                       # (`v: unbound variable`, rc=1).
                                                       # MEASURED (#15023 review round 22,
                                                       # P3/B)
        "$(echo resolve | cat -n|-b|-E|-A|-e)"         # a `cat` OPTION makes the tail TRANSFORM
                                                       # its input instead of passing it, so
                                                       # bash's `$1` is `1` (for `-n`/`-b`) or
                                                       # `resolve$` (for `-E`/`-A`/`-e`) — NOT
                                                       # `resolve`. The scan assumes an
                                                       # unmodelled tail FORWARDS, so it falls
                                                       # back to `echo resolve`'s word and reds.
                                                       # MEASURED both faces (#15023 review
                                                       # round 23, P3/B): `od -An -c` on
                                                       # `$(echo resolve | cat -n)` gives
                                                       # `1 \t resolve`, while the pin reads RED.
                                                       # Declared here because round 22's
                                                       # `-`-cluster rule introduced it
                                                       # without naming it.

    Channels were added one review round at a time (the double-quoted
    `$'…'` one, the single-quoted verb one, the quoted-binding-value one, and the `echo`-arm one
    that round 14 re-measured and had to reclassify), and it had moved NINE → EIGHT earlier,
    when a
    `printf` FORMAT became a TEMPLATE rather than a choice —
    `$(printf 'hello %s' resolve)` resolves to `hello resolve` and is no longer an over-block.
    ⛔ THE `echo`-ARM ENTRY COUNTS, AND ITS OWN HEADER SAID IT DID NOT (#15023 review round
    15, P3 — MEASURED). It satisfies the list's admission test — RED while bash resolves
    nothing on that line, because `set -u` ABORTS the substitution — so it is a channel like
    the others, and the header above no longer states a total. A list whose disputed item is
    classified two ways in two adjacent sentences is how this list's length went stale three
    times.
    Every move is recorded rather than re-counted silently: the list is the authority, and
    every item in it is measured RED while bash resolves nothing on that line.

    ⛔ THE LIST WAS ALSO NOT CLOSED (#15023 review round 22, P3/B — MEASURED): that round's
    own probe found TWO MORE channels — a COMMAND-PREFIX assignment (`V=resolve bash … "$V"`)
    and an `echo v=resolve` that `_ASSIGNMENT_RE` binds — each RED while `set -u` aborts the
    line. They are added above rather than declared away, because "the list is the authority"
    is only true while the list is complete.

    Every one is category B and all are accepted rather than left unstated — the
    alternative is full quote-state tracking, and a false BLOCK costs a re-read while a
    false PASS ships a monitor that closes its own alert.
    """
    def _subst_default(m: re.Match[str]) -> str:
        name, op, default = m.group(1), m.group(2), m.group(3)
        bound = env.get(name)
        # ⛔ `${NAME:=word}` ASSIGNS; `${NAME:-word}` DOES NOT (#15023 review cycle 4, P2 —
        # MEASURED). POSIX: `${parameter:=word}` assigns `word` to the parameter when it is
        # unset or null, so a LATER `"$NAME"` sees it. This function returned the default
        # and dropped the assignment, so
        #
        #     : "${verb_probe:=resolve}"; bash …/auto-file-issue.sh "$verb_probe" --title x
        #
        # read GREEN — `_ledger_resolve_scan` returned `outside == []` and the REAL pin
        # passed end-to-end while bash dispatched `resolve` (measured: `bash -c 'resolve(){
        # echo HIT; }; : "${v:=resolve}"; "$v"'` prints HIT). The `:-` forms must NOT assign,
        # because bash does not — assigning there would be a new FALSE BLOCK.
        if op == ":=" and not bound:
            env[name] = default
            bound = default
        # ⛔ THE BARE `=` ASSIGNS TOO, AND ONLY WHEN UNSET (#15023 review cycle 5, P2 —
        # MEASURED). POSIX: `${parameter=word}` assigns when the parameter is UNSET (not
        # when it is set-and-null, which is the `:=` difference), so
        #
        #     : "${verb_probe=resolve}"; bash …/auto-file-issue.sh "$verb_probe" --title x
        #
        # read GREEN one operator away from the `:=` fix above — the class was closed for
        # one spelling of "this expansion assigns" and left open for the other. Ground
        # truth, a recording stub substituted for the substrate:
        #
        #     bash -ec ': "${v=resolve}"; auto-file-issue.sh "$v" --title x'
        #       -> STUB GOT: resolve --title x        (assigns)
        #     bash -ec ': "${v:-resolve}"; auto-file-issue.sh "$v" --title x'
        #       -> STUB GOT:  --title x               (`:-` does not assign — stays benign)
        if op == "=" and name not in env:
            env[name] = default
            bound = default
        # ⛔ THE ALTERNATE/MESSAGE OPERATORS ARE THE OTHER HALF OF THE SAME CLASS (#15023
        # review cycle 5, P2 — MEASURED). POSIX: `${parameter+word}` expands to `word` when
        # the parameter is SET (even if empty) and to nothing otherwise; `${parameter:+word}`
        # needs it set-and-non-null; `${parameter:?word}` expands to the VALUE or aborts the
        # command with `word` as the message. Leaving them outside `_PARAM_DEFAULT_RE` left
        # them as literal tokens that match nothing, so the pin certified GREEN on all three
        # while bash really handed the substrate the verb — ground truth, a recording stub
        # substituted for the substrate:
        #
        #     v=;         auto-file-issue.sh "${v+resolve}"  --title t -> STUB GOT: resolve --title t
        #     v=1;        auto-file-issue.sh "${v:+resolve}" --title t -> STUB GOT: resolve --title t
        #     v=resolve;  auto-file-issue.sh "${v:?boom}"     --title t -> STUB GOT: resolve --title t
        #     (unset)     auto-file-issue.sh "${v+resolve}"  --title t -> STUB GOT:  --title t
        #     (unset)     auto-file-issue.sh "${v:?boom}"     --title t -> bash: v: boom, rc=1
        #
        # ⛔ `?` RETURNS THE VALUE, NEVER `default`: the message is not what bash expands on
        # the success path, and returning it would be a NEW false BLOCK. On the FAILURE path
        # bash aborts the command, so nothing runs and the empty string is the true reading.
        if op in ("+", ":+"):
            hit = bound is not None if op == "+" else bool(bound)
            return default if hit else ""
        if op in ("?", ":?"):
            hit = bound is not None if op == "?" else bool(bound)
            return bound if hit else ""
        if op in (":-", ":="):          # `:` forms: unbound OR empty → default
            return bound if bound else default
        return bound if bound is not None else default   # bare forms: only unbound

    for _ in range(4):
        expanded = _PARAM_DEFAULT_RE.sub(_subst_default, flat)
        expanded = _VAR_REF_RE.sub(
            lambda m: env.get(m.group(1) or m.group(2), m.group(0)), expanded)
        expanded = _fold_substitutions(expanded, env)
        if expanded == flat:
            break
        flat = expanded
    return flat


def _is_ledger_resolve(norm: str, env: dict[str, str] | None = None) -> bool:
    """Is this logical line a ledger-RESOLVE entry point?

    ⛔ EVERY invocation on the line is judged, and the TEXT is flattened first
    (#15022 review cycle 13, P2 — MEASURED). Two holes were measured here:

    * only the FIRST substrate call on a logical line was inspected, so
      `auto-file-issue.sh file … && auto-file-issue.sh resolve …` — an ordinary second
      command with a literal path — read GREEN. `finditer` now judges every one.
    * the script PATH was matched character-for-character, so a literal `auto-file-issue\\.sh`
      or `auto-file-issue.s"h"` — both the same path to bash — read GREEN. The line is
      flattened (quotes and escapes removed) before the path is matched, which is also how
      `resolve_"ledger"` is recognised.

    ⛔ THE VARIABLE AND TRIVIAL-SUBSTITUTION RESIDUALS ARE NOW CLOSED (#15023 — MEASURED,
    not carried). This docstring used to declare them out of scope:

        "a verb built by COMMAND SUBSTITUTION (`$(echo resolve)` …) and a verb or path
         held in a VARIABLE need dataflow analysis, which is #15023's scope"

    Both were LIVE. MEASURED on two bases — `origin/main` (`40 passed`) and this branch's
    own library-route cut (`52 passed`) — with the mutant planted on the RED arm, every row
    below read GREEN while the substrate really resolved the ledger:

        verb_probe=resolve; bash …/auto-file-issue.sh "$verb_probe"    # earlier line
        verb_probe=resolve; bash …/auto-file-issue.sh "$verb_probe"    # same line
        path_probe=…/auto-file-issue.sh; bash "$path_probe" resolve
        helper_probe=resolve_ledger; "$helper_probe" "t" "w"
        bash …/auto-file-issue.sh $(echo resolve)

    They are now resolved: `_collect_bindings` reads the step's simple literal bindings,
    `_expand_bindings` folds them (transitively, to a bounded fixpoint) plus the one
    decidable substitution shape, and the verb and path are judged on what bash will
    actually pass. An UNRESOLVED name stays a `$name` token and matches nothing, so this
    adds detection without inventing a false BLOCK.

    ⛔ THE RESIDUAL IS DECLARED AT ITS REAL WIDTH, NOT AT "EVERYTHING ELSE NEEDS AN
    INTERPRETER" (#15023 review, P2 — MEASURED; an earlier cut of this paragraph named only
    the execution case and read as class closure). These are still GREEN on the RED arm and
    are NOT claimed closed — each was measured, and each needs scope or execution knowledge
    a lexical scan does not have:

        read -r v <<< resolve    ·  printf -v v resolve  ·  arrays (`a=(resolve)`, `${a[0]}`)
        set -- resolve; … "$1"   ·  `for v in resolve` loop variance
        ⛔ A TAIL THAT EMITS NOTHING YET IS NOT DETECTED AS A DISCARD (#15023 review round 23,
        P1/A — MEASURED, and this is the sibling of the round-19/20/21 defects): an unmodelled
        tail is ASSUMED to forward, so when it in fact prints nothing the fallback puts an
        earlier stage's word in verb position and a later live `echo resolve` goes unseen —
        `$(echo hi | sed 1d; echo resolve)`, `| grep resolve`, `| head -0`, `| tail -n +99`,
        `| awk '{exit}'` each read GREEN with a recording stub receiving `resolve`. `sed 1d`
        and `tail -n +N` are ordinary idioms. Telling the two apart needs whether the filter
        MATCHED — data flow, which this lexical scan declines — so the class is declared here
        rather than claimed closed  ·
        a STDIN REDIRECT WHOSE CONTENT IS THE VERB — `$(cat <<< resolve)` (here-string),
        a heredoc, or `cat </tmp/f` where `f` holds `resolve`: the content becomes `$1`
        (`$(cat <<< resolve)` measured GREEN while the stub received `resolve`; the
        `<file` and heredoc spellings are the same mechanism, named here rather than
        declared once and implied for its siblings — #15023 review round 23)  ·
        `{resolve,}` BRACE EXPANSION
        (`{resolve,}` is the word `resolve` to bash)  ·  `auto-file-issue.s?` PATHNAME
        (GLOB) EXPANSION of the PATH word — bash reads the DIRECTORY and the stub receives
        `resolve` (#15023 review round 22, P2/A — MEASURED)

        ⛔ THE LAST TWO ARRIVED THROUGH A FRESH-CONTEXT REVIEW OF THIS HEAD (#15023 review
        round 19, P2/A — MEASURED: pin GREEN, recording stub `ARGC=3 [resolve] [--title] [t]`,
        full suite `0 failed / 106 passed`). They are DECLARED rather than closed: a here-string
        emitter needs the same lexer pass as a redirection target, and brace expansion is a
        word-level rewriter — the same scope-increase argument as `printf -v` / `set --` above.
        An undeclared false PASS would be category A; declared, it is the accepted B class.
        ⛔ A HELPER THAT FORWARDS ITS OWN ARGUMENTS (`f() { bash … "$@"; }` + `f resolve`),
        and a HELPER WHOSE BODY READS A STEP-LEVEL BINDING rather than one bound inside
        it. BOTH MEASURED GREEN with the substrate really called (#15023 review round 13,
        P1 — ground truth: a recording stub at `.github/scripts/auto-file-issue.sh`
        printing `"$*"` received `resolve --title …` under each shape). This is the same
        class as `set -- resolve` + `"$1"` one line up — the verb arrives as a POSITIONAL
        or through a SCOPE the line-local scan does not carry — and it is declared here for
        the same reason: closing it means tracking each helper's call-site ARGUMENTS and
        judging a body against the caller's environment, which is a scope increase above a
        lexical scan of the step's lines. Named explicitly rather than left implied, because
        the file's rule is that a DECLARED gap is acceptable and an implied-covered one is
        is not; the row that measures both shapes is `(t)` in
        `test_the_red_arm_scan_is_graded_on_crafted_inputs` (it is a ROW, not a test
        method — an earlier cut of this sentence named a method that does not exist, which
        is the same defect as a stale residual: a pointer a reader cannot follow).
        a verb supplied by the workflow's ambient `env:` rather than bound in the step
        a substitution needing execution (a function call this scan cannot evaluate)

    ⛔ A TRAILING SUBSTITUTION IN THE EMITTER'S ARGUMENT LIST DISABLES THE FOLD, AND THAT IS
    A FALSE PASS — AN ORDINARY ONE, DECLARED HERE AT ITS REAL WIDTH (#15023 review round 19,
    P1/A — MEASURED). `_emitted_word` bails when its WHOLE argument list still carries `$(`,
    because the substitution may BE the operand (the `x_probe=$(echo $(bash … resolve))` case,
    where folding yields the PATH and deletes the call). But a substitution in a TRAILING
    position cannot change what the emitter prints, and this scan cannot tell the two apart
    without deciding whether the fold would reduce it:

        $(echo resolve $(true))            -> pin GREEN · stub: `ARG1=[resolve]`
        $(echo resolve "$(date +%s)")       -> pin GREEN · stub: `ARG1=[resolve] <ts>`

    The second is the ORDINARY spelling — a timestamp argument — so this is a live hole, not
    a constructed one. ⛔ TWO REFINEMENTS WERE TRIED AND BOTH TRADED IT FOR A WORSE ONE
    (MEASURED, and this paragraph is the only record of them):

      * testing the RETURNED word instead of the whole argument list turned
        `x_probe=$(echo $(bash … resolve))` GREEN — the fold had already reduced the inner
        span to the path, so nothing carried `$(` and the call left the text entirely;
      * testing the OPERAND POSITION on the PRE-FOLD text turned `$(echo "$(echo resolve)")`
        GREEN — that operand IS reducible, and bailing before the fold discarded the one
        shape the fold exists to decide.

    A correct fix has to ask "would the fold reduce THIS word to a literal?", i.e. run the
    fold speculatively per word and keep the answer — a second entry into the emitter, not a
    predicate on its text. Declared rather than fabricated.

    ⛔ THREE fd EDGE CASES ARE ALSO STILL GREEN, EACH A DELIBERATELY CONSTRUCTED SPELLING
    (#15023 review round 19, P3/A — MEASURED GREEN while the stub received `ARG1=[resolve]`):

        $(echo resolve >&1-)            the `>&N-` MOVE form: the target run swallows the `-`,
                                        so `1-` is compared and is not `1`
        $(echo resolve {fd}>>/dev/null) the `{fd}` guard advances over ONE `>`, so the
                                        operator's second `>` is re-read as a bare `>>`
        $(echo resolve 2>&1>&2; echo x) after a non-fd-1 `N>&M` the scan lands on the NEXT
                                        `>&`, whose preceding digit-run reads as fd 1

    And one undeclared OVER-BLOCK (#15023 review round 19, P3/B — MEASURED RED):
    `$((echo resolve))` is read as a command substitution although `$(( … ))` is ARITHMETIC —
    bash errors on it and dispatches nothing. Fail-closed, so category B, but it is a
    spelling the scan treats as an argv verb that this list did not name.

    Folding any of them would mean guessing, and a fabricated reading in a gate is worse
    than a declared gap. What IS closed is `NAME=<literal>`, chains of those,
    `${NAME:-literal}` / `${NAME:=literal}`, and `$(echo <literal…>)` /
    `$(printf '%s' <literal…>)` — together with the `` `echo …` `` / `` `printf '%s' …` ``
    spelling, which is the SAME command substitution to bash and was MEASURED GREEN here
    until `_BACKTICK_SUBST_RE` normalised it (`_expand_bindings` names the two shapes that
    remain open, and why they are a line-model limit rather than a missing decider).

    The decidable spellings stay caught, and were not weakened by any of the above:
    `$'resolve'` IS caught — and so is the MID-TOKEN spelling `re$'solve'`, which is `resolve` to bash and read GREEN    until the `$`-prefixed quote was normalised away before the strip (#15022 review cycle
    17, P3 — MEASURED; `origin/main`'s literal needle misses it too, so this is a live
    fail-open closed here rather than a regression). A quoted prose MENTION that flattens
    into `auto-file-issue.sh resolve` (e.g. inside a `file --why "…"` argument) is counted —
    fail-closed, and ungraded.

    ⛔ AND THE LIBRARY ROUTES ARE ROUTES (#15023 — MEASURED on this base): `af_resolve`,
    `af_close_issue` and `af_main resolve` are ordinary SUPPORTED spellings, not
    obfuscations, and they were the residual this pin's docstring handed to #15023. See
    `_LIBRARY_ROUTE_RE` for the measurement and the flattening argument that makes quoting
    irrelevant to them.
    """
    # ⛔ FOLD ON THE RAW TEXT, BEFORE THE QUOTE STRIP (#15023 review cycle 2, P3 —
    # MEASURED). The scanner needs the quotes to know that a `)` is LITERAL: after stripping,
    # `$(echo "res)olve")` becomes `$(echo res)olve)`, whose span ends at the first `)` and
    # emits `res` — and the leftover `olve)` then CONCATENATES with it into `resolve`, a
    # FALSE BLOCK on a word bash really emits as `res)olve`. Folding here, where the quotes
    # are still visible, gets both the span and the emitted word right. The fold inside
    # `_expand_bindings` is still needed for a substitution that arrives through a binding.
    flat = _flatten(_fold_substitutions(norm, env), env)
    # ⛔ THE VARIABLE AND TRIVIAL-SUBSTITUTION CLASSES ARE RESOLVED HERE, NOT DECLARED AWAY
    # (#15023). `"$v"` flattens to `$v` above and read GREEN even with `v=resolve` bound one
    # line up (MEASURED: 40 passed on `origin/main`, 52 on this branch's library-route cut,
    # for a live red-arm resolve). `env` carries the literal bindings `_collect_bindings`
    # found, so the verb and the path are judged on what bash will actually pass, not on the
    # spelling in the file. An UNKNOWN variable stays a `$name` token and still matches
    # nothing — no new false BLOCK from an unresolved name.
    # ⛔ `lstrip("$")` CONTRADICTED THAT SENTENCE (#15023 review round 11, P2 — MEASURED):
    # the one name that can NEVER "match nothing" was the verb itself, so `"$resolve"` and
    # `$$resolve` red the pin while bash passes no `resolve` at all (an unset variable, or a
    # PID-prefixed word). That is a false BLOCK whose prose said the opposite — the class
    # this file deletes elsewhere. A `$`-prefixed token is an UNRESOLVED reference and is
    # compared as written; the `$'…'` spelling never reaches here, because `_DOLLAR_QUOTE_RE`
    # has already normalised it before the strip.
    flat = _expand_bindings(flat, env or {})
    if _RESOLVE_HELPER_RE.search(flat) or _LIBRARY_ROUTE_RE.search(flat):
        return True
    for m in _SUBSTRATE_CALL_RE.finditer(flat):
        # ⛔ `rstrip(";|&)")` WAS DEAD CODE AND READ AS PROTECTION (#15023 review round 23,
        # P3/B — MEASURED): the pattern's verb class is `[^\s;|&<>()]+`, so none of those
        # characters can be in the capture. Removing it changes no verdict, and a strip that
        # can never fire is a claim with nothing behind it. Left as the bare comparison.
        token = m.group(1)
        if token == "resolve":
            return True
    return False


def _passthrough_candidates(streams: str) -> list[str]:
    """Lines carrying the substrate's pass-through warning, excluding `set -x` traces.

    ⛔ A TRACE LINE IS NOT THE WARNING (#15022 review cycle 10, P3 — MEASURED). With
    `set -x`, bash echoes `+ line='::warning::issue search matched … look-alike …'`, which
    contains both needles, so the pin asserted "the substrate's warning was DEMOTED to a
    plain log line" about an artifact where nothing was demoted. Trace lines (`+ ` / `++ `)
    are excluded; extracted here so the filter is graded on a synthetic stream.
    """
    return [ln for ln in streams.splitlines()
            if "matched" in ln and "look-alike" in ln
            and not ln.lstrip().startswith(("+ ", "++ "))]


def _hardcoded_span_calls(source: str) -> list[tuple[int, str]]:
    """(line, attr) for every hard-coded STEP-TEXT span search in a `test_*` method.

    ⛔ GRADED TWICE: by row (f) over the real file, and by a synthetic-arm row over
    constructed sources (#15022 review cycles 8-11). Every earlier shape of this check
    graded the NEEDLE and had a hole — a text search matched prose and the crafted test's
    own in-row evaluations while missing single-quote and `.find()` spellings; an
    argument-shape test missed concatenation and variable needles and accused an unrelated
    helper spelling `text.find("}\n")`. Keying on the RECEIVER closes them: in a `test_*`
    method, a `.index`/`.find`/`.rindex`/`.rfind` whose receiver still CARRIES the step text
    (a text-preserving projection of `_script()`) is a hand-rolled span. The crafted test is
    excluded BY NAME, so appending a test below it still grades.
    """
    import ast as _ast

    def _const_str(node) -> str | None:
        """The constant string an AST node evaluates to, or None when not constant."""
        if isinstance(node, _ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, _ast.BinOp) and isinstance(node.op, _ast.Add):
            left, right = _const_str(node.left), _const_str(node.right)
            if left is None or right is None:
                return None
            return left + right
        return None

    calls: list[tuple[int, str]] = []
    for fn in _ast.walk(_ast.parse(source)):
        # ⛔ EVERY FUNCTION, NOT ONLY THE `test_*` ONES (#15022 review cycle 13, P2 —
        # MEASURED). The receiver rule visited only `test_*`, so lifting the legacy span into
        # a module helper — the natural refactor — hid it completely: a module-level
        # `def _legacy_span(text): … text.index("\n  }\n") …` called from an arm gave
        # `41 passed`. `_is_step_expr` deliberately does not follow the step text through a
        # helper's PARAMETER, so the argument check below is what catches it.
        if not isinstance(fn, _ast.FunctionDef):
            continue
        if fn.name == "test_the_red_arm_scan_is_graded_on_crafted_inputs":
            continue
        # Constant strings bound in this scope, so a needle held in a local
        # (`_needle = "\n  }\n"`) is graded too, not only an inline literal.
        const_strs: dict[str, str] = {}
        for node in _ast.walk(fn):
            if (isinstance(node, _ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], _ast.Name)):
                value = _const_str(node.value)
                if value is not None:
                    const_strs[node.targets[0].id] = value
        # Names that hold the STEP TEXT. `_script` is seeded so a direct call's
        # projections (`_script().splitlines()`) are derivations too.
        step_names = {"script", "reindented", "_script"}

        # ⛔ PROPAGATE ONLY THROUGH TEXT-PRESERVING PROJECTIONS (#15022 review cycle 10,
        # P2 — MEASURED). A "references a step name anywhere" fixpoint ran away: `after =
        # _bash(script, …)` pulled in `after`, then `_pfx`, then `text`, and row (f)
        # accused `_pfx.rfind(")")`, a clause-boundary scan. Only expressions that still
        # CARRY the text count.
        def _is_step_expr(node, _names=step_names) -> bool:
            if isinstance(node, _ast.Name):
                return node.id in _names
            if isinstance(node, _ast.Subscript):
                return _is_step_expr(node.value)
            if isinstance(node, _ast.Call):
                f = node.func
                if isinstance(f, _ast.Name) and f.id == "_script":
                    return True
                if isinstance(f, _ast.Attribute):
                    if f.attr in {"splitlines", "split", "strip", "rstrip", "lstrip"}:
                        return _is_step_expr(f.value)
                    if f.attr == "join" and node.args:
                        return _is_step_expr(node.args[0])
            return False

        changed = True
        while changed:
            changed = False
            for node in _ast.walk(fn):
                if not isinstance(node, _ast.Assign):
                    continue
                if not _is_step_expr(node.value):
                    continue
                for t in node.targets:
                    if isinstance(t, _ast.Name) and t.id not in step_names:
                        step_names.add(t.id)
                        changed = True
        for node in _ast.walk(fn):
            if not isinstance(node, _ast.Call):
                continue
            _attr = node.func.attr if isinstance(node.func, _ast.Attribute) else None
            # HAZARD A — a span search on a receiver that still CARRIES the step text.
            if _attr in {"index", "find", "rindex", "rfind"} and _is_step_expr(
                    node.func.value):
                calls.append((node.lineno, _attr))
                continue
            # ⛔ HAZARD B IS CALLEE-BLIND (#15022 review cycle 13, P2 — MEASURED). Requiring an
            # ATTRIBUTE callee let an aliased bound method through untouched:
            # `idx = script.index; a = idx("resolve_ledger() {"); … idx("\n  }\n")` gave
            # `41 passed`. A hard-coded newline-plus-brace literal is the hazard whatever it is
            # passed to, so it is graded on the ARGUMENT for ANY call. The legitimate
            # `text.index("{")` / `text.find("\n")` helpers carry only ONE of the two
            # properties, so they are not accused.
            # ⛔ SECOND, RECEIVER-BLIND ROUTE TO THE SAME HAZARD (#15022 review cycle 13,
            # P2 — MEASURED). The hazard is a needle that hard-codes a NEWLINE-plus-BRACE
            # span, and that is visible in the ARGUMENT without knowing anything about the
            # receiver — which is what catches a helper's parameter, an aliased bound method
            # (`idx = script.index; idx("\n  }")`) and a needle held in a variable. The
            # legitimate `text.index("{")` / `text.find("\n")` helpers carry only ONE of
            # the two properties, so they are not accused.
            _arg = node.args[0] if node.args else None
            _needle = (const_strs.get(_arg.id) if isinstance(_arg, _ast.Name)
                       else _const_str(_arg))
            if (_needle is not None and "\n" in _needle
                    and ("{" in _needle or "}" in _needle)):
                _label = _attr or (node.func.id
                                   if isinstance(node.func, _ast.Name) else "<call>")
                calls.append((node.lineno, _label))
    return calls


def _any_ledger_resolve_in_order(pairs) -> bool:
    """Does any line of this slice resolve the ledger, with bindings threaded IN ORDER?

    The bindings must advance line by line: a definition whose body binds `v=resolve` and
    invokes `"$v"` is a resolver to bash, and judging each line against an EMPTY
    environment read it GREEN — the same fail-open class the main scan closes for the
    top-level step (#15023).
    """
    env: dict[str, str] = {}
    for _i, text in pairs:
        _collect_bindings(" ".join(text.split()), env)
        if _is_ledger_resolve(text, env):
            return True
    return False


def _ledger_resolve_scan(step_text: str) -> tuple[list[int], list[tuple[int, str]]]:
    r"""(inside, outside) ledger-resolve ENTRY POINTS relative to the green arm.

    ⛔ THE DEFINITION'S WHOLE SPAN IS EXCLUDED, NOT JUST ITS SIGNATURE (#14969 review, P2 —
    a FALSE BLOCK). The helper invokes the substrate once, INSIDE its braces; counting that
    line as an entry point red the pin on a behaviourally identical artifact (hoisting the
    inert definition above the guard — idiomatic bash, and what happens the moment a second
    green reading is added). A shell function resolves nothing until it is CALLED, so its
    body is not an entry point; filtering only the signature line is not enough, the body is
    what carries the substrate call.

    ⛔ AND THIS DERIVATION IS ITSELF GRADED, by
    `test_the_red_arm_scan_is_graded_on_crafted_inputs` — both tolerances above describe
    shapes the checked-in step does NOT have, so without crafted inputs a revert of either
    one is invisible to the whole suite (#15022 review round 29, P2 — MEASURED: restoring
    the signature-only filter, or the hard-coded two-space arm span, left all 39 pins that
    existed at the time green — the file was 39 tests before this one was added).

    ⛔ THE CLOSE LINE IS ONLY *MOSTLY* INSIDE THE DEFINITION (#15022 review cycle 4, P2 —
    MEASURED). The definition ends AT its `}`, not at the end of that line, so excluding
    the whole line also excluded a LIVE resolve written after the brace:
    `} ; resolve_ledger "$drift_title" "RED-ARM"` was invisible and this pin reported
    GREEN on an artifact origin/main reported RED — a strict loss of discriminating power,
    in the pin whose docstring promises it catches a resolve outside the arm whatever its
    spelling. Excluding NOTHING instead brings
    back the false BLOCK on a trailing comment (`} # end resolve_ledger`), so the close
    line is excluded only when its tail is blank or opens a comment.
    """
    lines = step_text.splitlines()
    guard_start, guard_end = _green_arm_line_span(lines)
    #: ⛔ THE GUARD'S OWN NEGATIVE BRANCH (#15023 review cycle 5, P1 — MEASURED). `else` is
    #: the NEGATION of `if [ "${RC:-}" = "0" ]`, so a resolve after the first arm-depth-0
    #: `else`/`elif` runs on a RED reading. Found once, by `if`/`fi` DEPTH from the guard's
    #: line, so a nested `if`'s own `else` is not mistaken for the guard's.
    def _guard_else_start() -> int | None:
        # ⛔ THE SAME GRAMMAR `_green_arm_line_span` READS, NOT A SECOND ONE (#15023 review,
        # P2 — MEASURED). Counting `^if`/`^fi` at COLUMN 0 only, with no comment or
        # quoted-span blanking, is a weaker lexer than the authoritative span reader, and the
        # mismatch silently DISABLES this rule: bash's ordinary one-line
        # `if true; then :; fi` inside the arm bumped the depth and never decremented it, so
        # the guard's real `else` was read at depth 2, `_else_start` came back None, and the
        # guard's negative branch — where a resolve runs on a RED reading — was classified
        # INSIDE again (MEASURED: real pin PASSED, `bash -n` rc=0 on the mutant).
        #
        # So: blank `#` comments and quoted spans with `_bash_code_text`, count `if`/`fi` PER
        # LINE with the same `_IF_OPENER_RE` and the same `_fi_closes` CLOSER PREDICATE the
        # span reader uses (a balanced one-liner is therefore neutral, and an ARGUMENT `fi`
        # closes nothing in either reader — #15023 review rounds 24 and 25), and match
        # `else`/`elif` as a RESERVED
        # WORD at ANY column — requiring whitespace or `;` after it, so a `case` arm spelled
        # `else)` is a pattern and not the guard's branch (that shape was MEASURED as a false
        # BLOCK under the column-0 rule).
        _depth = 0
        # ⛔ LOGICAL LINES HERE TOO (#15067 review round 34, P1/A — MEASURED). The span reader
        # was moved onto `_step_logical_spans` and this walk was left reading PHYSICAL lines,
        # so `els\` + `e` — which bash tokenizes as the reserved word `else` — was invisible to
        # exactly the rule that looks for the guard's branch: measured on the checked-in step,
        # `_ledger_resolve_scan` returned `outside == []` (GREEN) while the RC=1 run's stub
        # received `resolve --title t --why w` and the whole suite passed at 159.
        for _lfirst, _llast, _ltext, _lsegs in _step_logical_spans(lines):
            if _llast < guard_start or _lfirst > guard_end:
                continue
            _i = _lfirst
            _code = _bash_code_text(_ltext)
            if _code is None:
                return None                     # unmatched quote: unreadable, do not guess
            if _lfirst <= guard_start <= _llast:
                _depth = 1                      # the guard line opens the arm's own `if`
                continue
            # ⛔ DEPTH IS EVALUATED AT THE TOKEN'S POSITION, NOT AT THE LINE'S START
            # (#15023 review, P1/P2 — MEASURED). `fi; else` is valid bash: the line's
            # own closer belongs to the INNER `if`, and the `else` that follows it is the
            # GUARD's. Testing `_depth` before applying that closer read depth 2, missed the
            # guard's branch, and the pin certified GREEN on a resolve that runs on a RED
            # reading. The same sequencing made a nested one-line
            # `if …; then …; else resolve_ledger …; fi` INSIDE the arm look like the
            # guard's branch — a NEW false BLOCK. Counting the prefix settles both.
            # ⛔ AND `e(?:lse|li(?:f)?)` MATCHED THE BARE WORD `eli` (#15023 review, P3 —
            # MEASURED: `for eli in a; do :; done` was read as a branch line and red the pin
            # on a correct artifact). The alternatives are spelled out.
            # ⛔ EVERY `else`/`elif` ON THE LINE IS EXAMINED, NOT JUST THE FIRST (#15023
            # review, P1 — MEASURED, and a REGRESSION against the parent). `re.search`
            # finds only the first token; when that one is a NESTED one-liner's branch
            # (`_d_pre == 2`) the loop fell through to whole-line depth accounting and never
            # looked at the GUARD's `else` later on the same line, so
            # `… ; fi; else resolve_ledger …` left the guard's branch INSIDE and the pin
            # certified GREEN while bash ran it on a RED reading (parent refused it).
            # ⛔ AND A `case` PATTERN SPELLED `else )` IS NOT THE GUARD'S BRANCH (#15067
            # review round 34, P2/B — MEASURED). The word matcher accepted `else ` before a
            # pattern's `)`, so a semantics-neutral
            #     case "${VERDICT:-x}" in / else ) : ;; / esac
            # inside the arm made the walk return that line as `_else_start`, the three REAL
            # green-arm resolves fell outside it, and the pin reddened with "NO ledger-resolve
            # entry point sits inside the green arm" — a false BLOCK whose diagnosis is false
            # about the artifact (`bash -n` rc 0; the edit is a runtime no-op). A reserved
            # `else` can never be followed by `)`, so the negative lookahead is sound.
            for _else_m in re.finditer(
                    r"(?<![\w.])e(?:lse|lif)(?=[\s;]|$)(?!\s*\))", _code):
                _pre = _code[:_else_m.start()]
                # ⛔ THE PREFIX COUNT USES THE SAME PREDICATE **AND THE SAME ORDERED WALK**
                # (#15067 review finding 1, P2 — MEASURED). Two count-sums here were a
                # second grammar: they agreed with the span reader only while the span
                # reader happened to use the same nets. `_arm_depth_through` reads the line
                # through the ONE shared token list, so `fi` before `else` (a nested block
                # closing, then the GUARD's branch) is counted at its own position instead of
                # by a sum whose result does not depend on where the tokens sit.
                _d_pre, _pre_closed = _arm_depth_through(_pre, _depth)
                if _pre_closed:
                    # The guard's own `fi` precedes this `else` on the same line, so the
                    # arm has already closed and nothing here is its branch.
                    break
                if _d_pre == 1:
                    # the PHYSICAL line the `else` token sits on, so the message names a line
                    return _phys_of(_lsegs, _else_m.start())
            # ⛔ THE END-OF-LINE ACCOUNTING IS THE SPAN READER'S GRAMMAR, AND IT IS NOW THE
            # SAME CODE — ONE WALK, CALLED BY BOTH READERS (#15067 review findings 1-2, P2 —
            # MEASURED). This block has drifted from the span reader TWICE, and each time the
            # divergence was silent:
            #
            #  * round 23 (#15023, P1/A) measured the OPPOSITE drift — `opens - closers`
            #    applied to EVERY line made an ordinary arm line whose last word is `fi`
            #    (`echo fi`, `x=fi`, `printf '%s\n' fi`, `echo done fi`) drive the depth to 0,
            #    return `None` silently and leave the guard's `else` — where a resolve runs on
            #    a RED reading — classified INSIDE while the whole suite stayed green. That
            #    innocent-line direction is now held by `_fi_closes`' command-position
            #    conjunct rather than by a second copy of the rule here: an ARGUMENT `fi` is
            #    not a token in EITHER reader.
            #  * round 31 taught `_green_arm_line_span` to attribute a readable closer
            #    WHEREVER it stands and left this walk on the old `^if`/bare-`fi` gating, so
            #    its depth became an INFLATION of the span reader's. MEASURED on the
            #    checked-in step with `if true; then :` + `echo x; fi` inserted in the arm and
            #    a crafted `else` resolve: `inside=[200, 201, 202, 205]`, `outside == []` —
            #    GREEN on the #2140 hazard. A semantics-free reflow of one nested `fi`
            #    (`    fi` -> `    echo x ; fi`) is enough (round 32, P2/B — MEASURED), and
            #    `test_a_mid_line_fi_in_the_arm_does_not_hide_the_guards_branch` +
            #    `test_the_else_walk_reads_a_closer_on_an_ordinary_line_too` grade it.
            #
            # So the walk keeps no rule of its own any more: `_arm_line_tokens` is the ONE
            # list of `if`/`fi` tokens both readers step through, and `_arm_depth_through`
            # applies them IN SOURCE ORDER (#15067 review finding 2, P2 — MEASURED). A net
            # count reads `fi; if [ -n "${V:-}" ]; then` — the guard's real closer SHARING
            # ITS LINE with a new opener — as neutral (`+1 -1`), so the arm spanned a whole
            # block past the guard (derived end 205 against a real 203 on the checked-in
            # step) and a resolve there was classified INSIDE.
            _depth, _closed = _arm_depth_through(_code, _depth)
            if _closed:
                # ⛔ AND A DIVERGENCE IS LOUD, NOT A SILENT `None` (#15023 review round 23,
                # P1/A). With one walk the depth can only reach 0 at the guard's own `fi`,
                # which is `guard_end` — the span reader already found it there. An earlier
                # close means the two readers disagree, and a silent `None` would classify
                # the guard's negative branch INSIDE: the fail-open direction. ⛔ WHAT THIS
                # ASSERTION IS, STATED HONESTLY (#15067 review finding 1, rule 3): a
                # CROSS-CHECK between two traversals of ONE token list — not the hazard's
                # protection, which now holds by construction. Round 31's version was inert
                # because the walk counted a strict SUBSET of the span reader's closers, so
                # it could only ever close late; with one walk it fires only if a future edit
                # splits them again (a different starting `_depth`, a narrower loop bound, a
                # weaker token predicate on one side). Kept because that is exactly how this
                # rule broke twice, and it costs one line — a backstop, like
                # `assert end is not None`, not a guarantee.
                assert _llast >= guard_end, (
                    f"the else-branch walk closed the green arm at line {_llast + 1}, before "
                    f"the span reader's `fi` at line {guard_end + 1} — the two readers "
                    "disagree about the arm's extent, so the guard's negative branch "
                    "cannot be located and no verdict resting on it is evidence")
                return None                     # the arm already closed — no branch
        return None

    _else_start = _guard_else_start()
    # ⛔ EXCLUDE EVERY FUNCTION DEFINITION'S SPAN, NOT ONE NAME'S (#15022 review cycle 10,
    # P2 — MEASURED). Excluding only `resolve_ledger`'s span made this rule name-specific:
    # an inert `bookkeep() { resolve_ledger "$1" "$2"; }` hoisted above the guard — never
    # called, behaviourally identical — red both scan pins with "a HOISTED inert definition
    # reds the pin", asserting a live hazard that does not exist. The rule the pin's own
    # message states ("a shell function resolves nothing until it is CALLED") is general, so
    # the exclusion is too.
    def_spans: list[tuple[int, int, bool]] = []
    for _name, _m in _fn_definitions(step_text):
        # An unrelated helper spelled `name () {` / `name()  {` must not red this pin with
        # "the step defines no `name() {`" — the scan does not care about that function, so
        # a spelling it cannot span-read is SKIPPED rather than raised (#15022 review
        # cycle 10, P2 — MEASURED: `bookkeep () {` raised a false AssertionError).
        #
        # ⛔ A RESIDUAL STOOD HERE AND IT WAS STALE (#15023 review cycle 7, P3 — MEASURED).
        # It claimed `rp(){`, `rp()   {` and `rp () {` are enumerated but then fail
        # `_bash_fn_line_span`, so a call to such a helper on the red arm would read GREEN.
        # All three clauses are false against this code: `_fn_opener("rp").match("rp () {")`
        # returns True, `_bash_fn_line_span([… "rp () {" …], "rp")` returns the span, and
        # end-to-end `_ledger_resolve_scan` catches the hoisted-and-called spelling for all
        # four of `rp() {`, `rp()   {`, `rp () {` and `rp(){` (`outside=[302]`), while the
        # hoisted-and-never-called one stays GREEN (`outside=[]`) — both directions correct.
        # A declared residual asserting a hole that has been closed is worse than none: it
        # invites a fix cycle on work already done (#15040 was closed by `_fn_opener`,
        # cycle 13), so it is deleted rather than re-worded.
        try:
            _first, _last = _bash_fn_line_span(lines, _name)
        except AssertionError:
            continue
        if any(_first == f for f, _l, _i in def_spans):
            continue
        _tail = _bash_fn_close_tail(lines, _name).strip()
        # ⛔ A `\` AT THE END OF A COMMENT DOES NOT CONTINUE THE LINE (#15022 review
        # cycle 6, P1 — MEASURED). Bash terminates a `#` comment at the PHYSICAL newline,
        # so `} # note \` + a resolve on the next line RUNS it; counting that joined line is
        # the fail-closed choice, and a continuation carrying nothing executable still
        # contributes no token.
        _inert = ((_tail == "" or _tail.startswith("#"))
                  and not lines[_last].rstrip().endswith("\\"))
        def_spans.append((_first, _last, _inert))
    # ⛔ A DEFINITION IS INERT ONLY WHILE NOTHING CALLS IT (#15022 review cycle 11, P1 —
    # MEASURED). The previous cut dropped EVERY definition's span unconditionally, so a
    # wrapper helper that IS called outside the green arm was invisible:
    # `bookkeep() { bash …/auto-file-issue.sh resolve …; }` + `bookkeep "$drift_title" …`
    # after the `fi` read GREEN while the substrate really did resolve the ledger on the red
    # path — the generalisation turned the accept-shape and the hide-shape into the same
    # text. The second half of the rule the docstring states ("…until it is CALLED") is now
    # implemented: a name whose body resolves the ledger is tracked, and any line outside the
    # arm that INVOKES it is an entry point.
    _norm_lines = [(i, " ".join(t.split())) for i, t in _step_logical_lines(lines)]
    def _calls_any(norm: str, names: set[str]) -> bool:
        return any(re.search(rf"(?<![\w.-]){re.escape(nm)}(?![\w-])", norm)
                   for nm in names)

    _defs: list[tuple[str, list[tuple[int, str]]]] = []
    for _name, _m in _fn_definitions(step_text):
        _first_line = step_text.count("\n", 0, _m.start())
        _span = next(((f, l_) for f, l_, _i in def_spans if f == _first_line), None)
        if _span is None:
            continue
        _f, _l = _span
        _defs.append((_name, [(i, t) for i, t in _norm_lines if _f <= i <= _l]))

    resolver_names: set[str] = set()
    # ⛔ THE TRACKING IS TRANSITIVE, NOT DEPTH-1 (#15022 review cycle 14, P2 — MEASURED).
    # A body that only CALLS another resolver is itself a resolver to bash: with
    # `inner(){ …resolve…; }` and `outer(){ inner "$1"; }`, calling `outer` outside the arm
    # resolved the ledger while this scan read GREEN — the fail-open direction. The closure
    # therefore runs to a FIXPOINT: a def is a resolver if its body resolves the ledger OR
    # calls a name already known to. A one-pass build missed depth 2 and deeper.
    _changed = True
    while _changed:
        _changed = False
        for _name, _body in _defs:
            if _name in resolver_names:
                continue
            if (_any_ledger_resolve_in_order(_body)
                    or any(_calls_any(t, resolver_names) for _i, t in _body)):
                resolver_names.add(_name)
                _changed = True
    calls: list[tuple[int, str]] = []
    # ⛔ THE BINDINGS ADVANCE WITH THE SCAN, THEY ARE NOT A WHOLE-STEP DICTIONARY (#15023).
    # A dictionary built from the entire step would resolve `"$v"` against an assignment
    # written AFTER it, which bash would run as an empty string — a false BLOCK, the
    # direction this file names as the acceptable one only when it cannot be avoided. Each
    # line's own bindings are applied before the line is judged, which is what makes the
    # same-line spelling (`v=resolve; bash … "$v"`) read as the resolve it is.
    _env: dict[str, str] = {}
    for i, text in _step_logical_lines(lines):
        norm = " ".join(text.split())
        _collect_bindings(norm, _env)
        # ⛔ A COMMENT RESOLVES NOTHING (#15022 review cycle 6, P2 — MEASURED). Counting a
        # `#` line as an entry point is a false BLOCK on a semantics-free edit (adding a
        # doc comment), with a diagnosis asserting a live hazard that does not exist — this
        # file's own style is dense with comments naming `resolve_ledger`.
        if norm.startswith("#"):
            continue
        # ⛔ A QUOTED PATH OR A QUOTED VERB IS THE SAME INVOCATION (#15022 review cycle 8,
        # P1 — MEASURED). `bash ".github/scripts/auto-file-issue.sh" resolve` closes the
        # quote before the space, and `bash …/auto-file-issue.sh "resolve"` quotes the verb
        # itself; the substrate dispatches on `$1`, so quoting changes nothing at runtime
        # (`.github/scripts/auto-file-issue.sh` → `local cmd="${1:-}"` … `case "$cmd" in
        # file|resolve)`). A needle that required the verb BARE certified GREEN on artifacts
        # that resolved the ledger while a MISMATCH was live — the exact #2140 hazard this
        # pin exists to refuse. The needle now tolerates a quote on either side and inside
        # the verb.
        # ⛔ NO RESIDUAL IS DECLARED HERE ANY MORE, BECAUSE THIS ONE IS CLOSED (#15023 review
        # cycle 9, P3 — MEASURED). This comment said "a path or verb held in a VARIABLE needs
        # dataflow, is #15023's scope, and is not claimed here" — three lines above the
        # `_is_ledger_resolve(norm, _env)` call that IS this PR's claim. A declared residual
        # asserting a hole that has been closed is worse than no note at all: it invites the
        # next lane to re-open work that is graded, exactly the class this file deletes at
        # "A declared residual asserting a hole that has been closed is worse than none".
        # The residual that remains is the NARROWER list at `_expand_bindings`.
        # A word SPLIT across a continuation (`resolve_le\` newline `dger`) is NOT a
        # residual: the joiner deletes the pair exactly as bash does, so the reconstructed
        # token reaches this needle. Row (m4) grades it.
        # ⛔ THE HELPER NAME IS MATCHED ON THE FLATTENED LINE, LIKE THE VERB (#15023 review
        # round 11, P1 — MEASURED). The name was searched on the RAW line, so
        # `hoist_prob\e` — which bash resolves to the helper `hoist_probe` (a backslash is
        # removed before the command lookup) — called a resolving helper and read GREEN
        # while a recording stub received `resolve --title t`. That is the identical
        # spelling-evasion class the VERB needle was fixed for (#15022 cycle 12: `\resolve`,
        # `r\esolve`, `r""eso""lve`), reintroduced one reader over. The flattened line is
        # what a name is looked for in — and it must be the SAME flattening the verb gets,
        # not a second one that happens to look similar: the first cut here stripped quotes
        # and backslashes but DID NOT decode `$'…'`, so `hoist_prob$'\x65'` (which is
        # `hoist_probe` to bash) built the name `hoist_prox65`, matched nothing, and read
        # GREEN while the stub received `resolve --title t` (#15023 review round 14, P1 —
        # MEASURED). One decoder, `_flatten`, for both readers.
        _name_text = _flatten(norm, _env)
        if not (_is_ledger_resolve(norm, _env)
                or any(re.search(rf"(?<![\w.-]){re.escape(nm)}(?![\w-])(?!\s*[:=])",
                                 _name_text)
                       for nm in resolver_names)):
            continue
        if any(f <= i < l_ or (i == l_ and inert) for f, l_, inert in def_spans):
            continue
        calls.append((i, norm))
    # ⛔ THE GUARD LINE IS THE ARM'S OWN OPENING, AND ONLY ITS `then` TAIL IS GATED
    # (#15022 review cycle 13, P3 — MEASURED). The strict open interval reported a resolve
    # written on the guard line after its `then` as "reachable from a RED reading", by a
    # message that contradicted itself — it named the same line as the block's start. Such a
    # call runs ONLY when `RC == 0`, so it is inside the arm. A resolve BEFORE the `then`
    # (`if resolve_ledger …; then`) runs unconditionally and stays OUTSIDE: that is the
    # fail-open direction, which is why this is not simply `guard_start <= i`. The `fi` line
    # stays excluded — a resolve after `fi` on that line is genuinely outside the block.
    def _inside(i: int, text: str) -> bool:
        # ⛔ AN `else`/`elif` BRANCH OF THE GUARD RUNS WHEN `RC != 0` (#15023 review cycle 5,
        # P1 — MEASURED). The arm's extent is the whole `if … fi` span, so a resolve in the
        # guard's OWN negative branch was classified INSIDE and the pin certified GREEN on
        # the exact #2140 hazard it exists to refuse:
        #
        #     if [ "${RC:-}" = "0" ]; then … else resolve_ledger … fi
        #
        # MEASURED on a copy with that branch added: `_ledger_resolve_scan` → `outside=[]`,
        # the real pin PASSED, the suite was `69 passed`. ⛔ THE RUNTIME LEG OF THAT
        # MEASUREMENT WAS NOT WHAT IT LOOKED LIKE (#15023 review cycle 11, P3 — MEASURED):
        # `resolve_ledger` is DEFINED inside the green arm, so on the RED path the call is
        # `resolve_ledger: command not found` (masked by the `|| true`) and it closes no
        # ledger; the canary title the stub log held came from the later `file` call. The
        # RULE is still right — the scan classified the branch INSIDE and the pin certified
        # GREEN — and the end-to-end runtime hazard is graded by the rows that call the
        # substrate DIRECTLY (`bash …/auto-file-issue.sh resolve …`), which really resolve.
        # `else` is the NEGATION of the gate, so everything from the first arm-depth-0
        # `else`/`elif` to the arm's `fi` is OUTSIDE — the fail-closed direction.
        if _else_start is not None and _else_start <= i < guard_end:
            return False
        if guard_start < i < guard_end:
            return True
        if i != guard_start:
            return False
        _head, _sep, _tail = text.partition("then")
        if not _sep:
            return False
        # ⛔ THE `not _is_ledger_resolve(_head)` CONJUNCT WAS UNREACHABLE AND READ AS
        # PROTECTION (#15023 review round 23, P3/B — MEASURED: replacing this return with
        # `_is_ledger_resolve(text)` changes no verdict, suite green either way). `_head` can
        # only be non-empty when the guard line carries text BEFORE `then` — and
        # `_is_green_arm_guard` refuses every such spelling, so `guard_start` is always a
        # clean guard whose head is `if [ "${RC:-}" = "0" ];` and never a resolve. A
        # conjunction that can never be false is not a safety property, it is a claim with
        # nothing behind it; it is removed rather than kept as decoration. The RULE it was
        # trying to state is real and stays in the prose above: a resolve in the CONDITION
        # runs unconditionally and is OUTSIDE — which is why a guard line carrying one is not
        # the guard at all, and the arm is then unreadable rather than silently wider.
        return _is_ledger_resolve(_tail)

    inside = [i for i, t in calls if _inside(i, t)]
    outside = [(i, t) for i, t in calls if not _inside(i, t)]
    return inside, outside


def _bash(script: str, *, env: dict, cwd: Path) -> subprocess.CompletedProcess:
    """Run the step the way the RUNNER does: `bash -e -c` (see module docstring)."""
    base = {k: v for k, v in os.environ.items()
            if not k.startswith(("GH_", "GITHUB_", "RC", "VERDICT"))}
    base["PATH"] = os.environ.get("PATH", "")
    merged = {**base, **env}
    return subprocess.run(["bash", "-e", "-c", script],
                          cwd=str(cwd), env=merged,
                          capture_output=True, text=True, timeout=120)


def _streams(done: subprocess.CompletedProcess) -> str:
    """Both streams, because the RUNNER parses workflow commands from STDOUT too.

    A scan of `stderr` alone is a no-op gate over half the annotation surface: the
    sibling driver (`.github/workflows/test-graph-reaper.yml`) emits its own
    `::warning::` on stdout with no redirection."""
    return f"{done.stdout}\n{done.stderr}"


def _plain(s: str) -> str:
    """Emphasis stripped before matching: the runbook bolds its load-bearing words
    (`the note **EXISTS**`), and a pin defeated by a `**` would false-red on a
    cosmetic edit while still missing a real revert.

    ⛔ BOTH Markdown emphasis characters are stripped, `*` AND `_` (#14969 review
    round 7). Stripping only `*` left the OTHER spelling of the same emphasis as a
    false PASS: `_` is a WORD character to Python's `re`, so `\b(?:open|…)\b`
    cannot match `_OPEN_` — the state term went ungraded and the pin stayed green
    on a claim it exists to refuse (measured: `the state is _OPEN_` kept all ten
    pins green, while `**OPEN**` and plain `OPEN` both red it).

    ⛔ THE TYPOGRAPHIC APOSTROPHE IS A ONE-KEYSTROKE BYPASS OF EVERY CONTRACTION
    (#14969 review round 26, P1). `_RETRY_DENIAL`'s `won't`/`isn't`/`doesn't` were
    matched literally, so an autocorrected `won’t` (U+2019) was not a denial AT ALL and
    kept every pin green (measured: `won’t be retried by the next green tick`,
    `isn’t retried …`, `doesn’t get retried …`). `_plain()` is the single normalisation
    point, so the fold belongs HERE — the same reasoning that made every dash an
    autoformatter produces a clause boundary two definitions up. `_NEG_GOVERNS` carries
    `can't` and is shared with the STATE predicate, so the same blind spot existed one
    arm over and is closed by the same line."""
    return s.replace("*", "").replace("_", "").replace("\u2019", "'").lower()


# ⛔ `_benign_headings` WAS DEFINED HERE AND READ BY NOTHING (#14969 review round 27, P2
# — MEASURED: `grep -c _benign_headings` returned 1, its own `def`). It was worse than
# dead: its comment described the detector's rule as "any command NOT in this list is
# treated as reddening", which `_reddening_annotations` does NOT do — it reds only a
# REGISTERED `error` and lets `::notice::`/`::debug::`/`::group::` through on the
# registration gate below. A future editor wiring the constant up would have imported
# the wrong rule, so the constant is deleted rather than left to be picked up.

#: The runner's V2 command set, verbatim (`ActionCommandManager.cs:34-46`: `stop-commands`
#: plus every registered extension's `Command`). ⛔ `resume-commands` is NOT in it —
#: `grep -rn 'resume-commands' src --include=*.cs` over `actions/runner` returns nothing —
#: which is why a `::` prefix is NOT evidence that V2 parsed the line (#14969 review round
#: 25, P2). A `::resume-commands:: …` line therefore falls through to the LEGACY parser and
#: its `##[error]` really does annotate.
_V2_REGISTERED = frozenset({
    "add-mask", "add-matcher", "add-path", "debug", "echo", "endgroup", "error",
    "group", "internal-set-repo-path", "notice", "remove-matcher", "save-state",
    "set-env", "set-output", "warning", "stop-commands",
})

#: ⛔ THE LEGACY PARSER'S ACCEPTANCE RULE, NOT AN APPROXIMATION OF IT (#14969 review
#: rounds 24 and 25, P2). `ActionCommand.TryParse` takes ONE lookup at the FIRST `##[`
#: (`ActionCommand.cs:132`, `IndexOf(Prefix)` — no rescan), reads the name as the text up to
#: the first SPACE (`:146-156`), and requires a closing `]` (`:139`). So only the FIRST
#: prefix can ever be acted on, and only with an exact (case-insensitive) registered name.
#: REJECTED by the runner, so they must NOT red a correct fix:
#:   `##[ error]`       -> name `" error"`, spaceIndex==0 -> `""` -> unregistered
#:   `##[\terror]`      -> a tab is not the name/property separator
#:   `##[error boom`    -> no `]` -> `rbIndex < 0` -> false
#:   `##[error,file=x]` -> name is `error,file=x`; legacy splits properties on `;`, not `,`
#:   `##[bogus] then ##[error] x` -> the FIRST prefix is `bogus`; the runner never rescans
#: `erroring`/`errors` are excluded because that name would not match.
_LEGACY_PREFIX_RE = re.compile(r"##\[([^\] ]*)(?: [^\]]*)?\]")


def _v2_command_name(line: str) -> str:
    """The V2 command name `TryParseV2` would read, or `""` if the line is not V2-shaped."""
    s = line.lstrip()
    if not s.startswith("::"):
        return ""
    rest = s[2:]
    cut = len(rest)
    for sep in (" ", ":"):
        i = rest.find(sep)
        if i != -1:
            cut = min(cut, i)
    return rest[:cut].lower()


def _legacy_error_at_first_prefix(line: str) -> bool:
    """True iff the FIRST `##[` carries the `error` command, as `TryParse` decides."""
    m = _LEGACY_PREFIX_RE.search(line)
    return bool(m) and m.group(1).lower() == "error"


#: ⛔ ONE IMPLEMENTATION OF "DOES THIS TEXT CLAIM THE ISSUE IS IN A STATE". Three
#: different ad-hoc graders of this same claim produced three different defects across
#: five review rounds — an enumerated spelling list (ordinary phrasings missing), a naive
#: `"open" not in text` (false-red `UNVERIFIED, not OPEN`), and a line-wide negation scan
#: (a negator in an earlier clause excused a claim in a later one). The class only
#: converged once the *predicate* was written down once, with a decision table.
#:
#: WHAT IS GRADED — a state TERM is a CLAIM unless a negator governs it in its own
#: clause (the boundaries are the `_CLAUSE_BREAK` set below, and are NOT re-listed here:
#: a second copy of that list is the drift class this file keeps recording):
#:
#:   text                                         | graded as
#:   ---------------------------------------------|---------------------------
#:   `the issue stays OPEN`                       | CLAIM  (red)
#:   `it leaves the issue open`                    | CLAIM  (red)
#:   `the state remains open`                      | CLAIM  (red)
#:   `still CLOSED`                                | CLAIM  (red)
#:   `the issue is UNVERIFIED, not OPEN`           | denial (green)
#:   `UNVERIFIED rather than OPEN`                 | denial (green)
#:   `UNVERIFIED and cannot be called OPEN`        | denial (green)
#:   `it does not claim the issue is closed`       | denial (green)
#:   `nothing is closed by it`                     | denial (green)
#:   `no ledger state is unverified`               | denial (green)
#:   `nothing was claimed; the issue is still open`| CLAIM  (red — negator is in another clause)
#:
#: ⛔ WHAT IS **NOT** GRADED — ONE statement, so the residual cannot drift from itself:
#: this predicate adjudicates a state TERM and a negator in its own clause. It does not
#: parse English, so a fold-back written with NO state term passes: `the matter is
#: disputed` and `we are still waiting on it` both measure `[]`. (⛔ `the close is
#: disputed` is NOT such an example — `close` is a state term in `_STATE_TERMS`
#: below, so that one is refused; it was written here as a passing case and measured
#: the opposite.) A negator before the term is read as a DENIAL, in both directions:
#: `the issue was never closed`
#: and `the issue is not open` both measure `[]`, and the second is a TRUE denial that
#: stays green — an earlier draft of this comment claimed it was refused, which is false.
#: The scope is DELIBERATELY narrow and the honest claim is "the graded phrasings in the
#: table above", not "every way of saying it": five rounds of regex refinements each
#: closed one bypass and opened a false block, so re-opening this needs a structured
#: state the code EMITS, not a better regex.
_STATE_TERMS = r"open|opened|closed|close|closure|resolved|pending|await\w*"
#: ⛔ TWO DENIAL VOCABULARIES, and the reason is SCOPE, not drift (#14969 review round
#: 10). `_NEGATOR` is applied to a CLAUSE WINDOW — the text between the last
#: `_CLAUSE_BREAK` and the state term — where a verb-binding denial such as `nothing` or
#: `rather` is doing real work (`nothing is closed by it`, `UNVERIFIED rather than OPEN`,
#: both in the decision table above). `_NEG_GOVERNS` is applied to a WHOLE GUARD, with no
#: clause bound, and there those same two words excuse a claim in a DIFFERENT clause:
#:   `(if the PATCH landed nothing is recorded and the issue stays OPEN …)`
#: measured RED at `cdd35bdd65` and GREEN at `56209cafd8`, because round 9 unified the two
#: sides onto `_NEGATOR` itself and `nothing` came along — a bypass, so the deletion gate
#: reads the narrow list. The difference is written down HERE rather than discovered
#: again, and the narrow list is deliberately fail-CLOSED (a refused correct artifact),
#: never fail-open.
#: ⛔ `unless` IS IN BOTH, AND THAT IS A TRADE WITH A COST, STATED (#14969 review round
#: 11). It is accepted as a conditional by the predicate's `_COND_WORD`, so leaving it out
#: of the denial vocabulary refused a CORRECT sub-case
#: (`(unless the PATCH landed, the issue stays OPEN and no later tick writes the record)`,
#: measured) — the same false-block `cannot` had, one conditional word over. The price is
#: the residual class above, one word over: a hedge that binds the CLAUSE rather than the
#: state term now excuses a flat `it leaves the issue OPEN`
#: (`… unless you disagree, it leaves the issue OPEN`, measured GREEN at the head that
#: added `unless`, RED before it). A clause-bounded `_NEG_WORD` would reinstate the false
#: block (measured), so the two are ONE trade and there is no bounded rule that separates
#: them — the false-block direction is the more likely of the two in a reword, and a
#: refused correct artifact is the failure class this file exists to prevent.
_NEG_GOVERNS = r"no|not|never|nobody|neither|nor|without|cannot|can't|unless"
_NEGATOR = re.compile(rf"\b(?:{_NEG_GOVERNS}|nothing|rather)\b")
#: ⛔ CONTRACTIONS ARE DENIALS TOO, AND THE BEFORE ARM'S POLARITY NOW RESTS ON THIS
#: (#14969 review round 25, P2). `_NEG_GOVERNS` carries `can't` alone, so a plain
#: inversion written with any other contraction passed the cause-clause scan — measured:
#: `a transient search fault won't be retried by the next green tick` and `… isn't
#: retried …` kept every pin green, while `never` and `does not` red. Kept SEPARATE from
#: `_NEGATOR` on purpose: widening the STATE predicate's vocabulary is a different
#: trade (a miss for a false block) and its decision table is not re-measured here.
_RETRY_DENIAL = re.compile(
    rf"\b(?:{_NEG_GOVERNS}|won't|isn't|aren't|doesn't|don't|hasn't|haven't|"
    rf"wouldn't|shouldn't|couldn't)\b")
#: ⛔ A DENIAL OF SOMETHING ELSE IN THE SAME SENTENCE IS NOT A DENIAL OF THE RETRY
#: (#14969 review round 26, P1). A bare presence test over the promise's sentence
#: FALSE-RED the arm's plainly-correct forms — measured, every pin red:
#:   `… is retried by the next green tick, not by the credential`
#:   `… is retried by the next green tick, and no operator action is needed`
#:   `… is retried by the next green tick, without operator action`
#: and the file names that direction as the unacceptable one. A negator whose object is
#: an AGENT or a NEED is about the operator, not about the retry, so those spans are
#: removed before the denial is read.
#: ⚠️ STATED RESIDUAL (measured, not chased): the filter admits a miss —
#: `… and no action by anyone will retry it` now reads green. So does a denial attached
#: across an AUTO-CORRECTED DASH (`… next green tick — which will not happen`), because
#: `_SENTENCE_BREAK` must not break on a dash there: the live sentence re-joined by a
#: dash (`… next green tick — a missing token or gh/jq is NOT …`) would then FALSE-RED.
#: Separating the two needs the same object binding one level further, and five rounds of
#: regex refinement in this file each closed one bypass and opened a false block. The
#: trigger to revisit is a state the CODE emits, not a better regex.
_RETRY_DENIAL_BENIGN = re.compile(
    r"\b(?:not|no|never)\b[^.;]{0,20}\bby\s+(?:the\s+)?(?:credential|operator|"
    r"hand|manual|human)\b"
    r"|\bno\b[^.;]{0,24}\b(?:action|intervention|step|repair|credential|further)\b"
    r"|\bwithout\b[^.;]{0,20}\b(?:operator|manual|human|further|additional)\b")


def _denies_the_retry(segment: str) -> bool:
    """A denial of the RETRY, not merely a negator in the same sentence.

    ⛔ IT NORMALISES FIRST, LIKE EVERY OTHER READER (#14969 review round 28, P2).
    This function matched the RAW segment while `_promises_a_retry`, `unnegated_state_terms`
    and `_is_true_sub_case` all went through `_plain()`, so the U+2019 fold the docstring
    above calls "the single normalisation point" did not reach here: `won’t be retried by
    the next green tick` was NOT a denial (measured, `_denies_the_retry` → `False`, against
    `True` for the ASCII form, while `_plain()` of both is the identical string). The two
    shipped call sites hand it already-`_plain`ed text, which is why nothing red — which is
    exactly why the gap needed closing by the code and a pin, not by the call sites."""
    return bool(_RETRY_DENIAL.search(_RETRY_DENIAL_BENIGN.sub("", _plain(segment))))
#: ⛔ PARENTHESES ARE CLAUSE BOUNDARIES TOO. Without them a negator in the PARENT clause
#: governs a claim inside a nested one: `… did not confirm it leaves the state UNVERIFIED
#: (if the issue stays OPEN, no tick will retry)` read `did not confirm` as the denial for
#: the guard's OPEN and went GREEN (measured). The assertion a state word belongs to does
#: not cross a bracket.
#: ⛔ ONE CONNECTIVE LIST, READ BY BOTH GATES (#14969 review round 10). Round 9 gave the
#: DELETION gate its own connective list, NARROWER than this one, so a claim the GRADER
#: already attributes to a new assertion was deleted along with the guard it followed:
#:   `… UNVERIFIED, if the PATCH did not land it is retried (no later tick writes the
#:    record), leaving the issue OPEN`                                   — measured GREEN
#: `leaving`/`then` are boundaries forty lines up and were missing from the deletion set,
#: and so were `thus`/`therefore`/`hence`/`consequently`/`meaning`/`whereupon` and the
#: bracket. A third hand-written list in a file whose thesis is that the predicate is
#: written down ONCE is itself the defect, so the alternation is stated once here.
_CLAUSE_CONNECTIVES = (
    r"and|but|so|which|while|yet|whereas|leaving|then|instead|however|though|although|"
    r"since|because|thus|therefore|hence|consequently|meaning|whereupon")
#: ⛔ EVERY DASH AN AUTOCONVERTER PRODUCES IS A BOUNDARY, not just the em dash
#: (#14969 review round 13, P1 — a BYPASS). The alternation used to be `\s*—\s*`
#: alone, so the ordinary artefacts an editor substitutes for `—` — the en dash, a
#: spaced hyphen, a doubled hyphen, an ellipsis — broke NO clause, and the window for
#: a state term then ran back into the PREVIOUS clause, where a denial excused it.
#: MEASURED at `abc403432e` by rewriting the real AT clause and running this file's
#: own pins (control: 11 passed):
#:   `… UNVERIFIED – the issue may stay OPEN (…)`   — 11 PASSED  (missed, U+2013)
#:   `… UNVERIFIED - the issue may stay OPEN (…)`   — 11 PASSED  (missed, hyphen)
#:   `… UNVERIFIED -- the issue may stay OPEN (…)`  — 11 PASSED  (missed)
#:   `… UNVERIFIED… the issue may stay OPEN (…)`    — 11 PASSED  (missed, U+2026)
#:   `… UNVERIFIED — the issue may stay OPEN (…)`   — 1 FAILED   (caught, em dash)
#: ⚠️ `{{1,2}}` is doubled ON PURPOSE — inside an f-string a bare `{1,2}` is a TUPLE
#: replacement, not a quantifier, and silently matches nothing.
_CLAUSE_BREAK = re.compile(
    rf"[.;:,]|\s*[—–]\s*|\s+-{{1,2}}\s|…|[()]|\b(?:{_CLAUSE_CONNECTIVES})\b")
#: THE RETRYABLE HALF, BY NAME — and the leading `\b` is LOAD-BEARING (#15023, P1 —
#: MEASURED). The pre-fix pattern was `search (?:fault|error|failure)` with NO left anchor,
#: so it also matched the tail of any word ENDING in `search`:
#:
#:     a transient research failure is retried by the next green tick
#:
#: satisfied "the retryable half is still named" — the cause it names is the RESEARCH,
#: not the ledger search, which is what the arm exists to tell an operator. Measured on
#: the pre-fix pattern: the mutant stayed `40 passed`; with the anchor it reds. The
#: pinned cause is a property of the SEARCH (`a transient search fault`), so the word
#: must be its own word.
#:
#: Module level so the crafted row grades ONE rule rather than restating it (#15023
#: review — a rule graded by a copy of itself cannot red when the copy moves).
_SEARCH_CAUSE = re.compile(r"\bsearch (?:fault|error|failure)\b")


def _search_cause_at(text: str) -> int:
    """Offset of the named retryable search cause in `text`, or -1."""
    m = _SEARCH_CAUSE.search(text)
    return m.start() if m else -1
#: ⛔ A SENTENCE BOUND IS NOT A CLAUSE BOUND, AND THE DIFFERENCE IS LOAD-BEARING (#14969
#: review round 25, P1). `_CLAUSE_BREAK` ends at a COMMA and at every connective, which is
#: right for attributing a state word to the assertion it belongs to — but it means a
#: denial attached AFTER the promise's own comma is read by no window: measured on the
#: live clause, `… retried by the next green tick, which will not happen`,
#: `… , unless the search keeps failing` and `… , though that will not happen` all kept
#: every pin green. Those are coherent single-sentence rewrites that state the retry will
#: NOT happen, so the promise's polarity is graded to the end of its SENTENCE: `;`, `.`,
#: any dash an autocorverter produces, and a bracket — but NOT the comma and NOT the
#: connectives, which is exactly what lets `, which/that/though/unless` stay inside.
_SENTENCE_BREAK = re.compile(r"[.;]|\s*[—–]\s*|\s+-{1,2}\s|…|[()]")
#: ⛔ SENTENCE AND CLAUSE PUNCTUATION ARE THE STRONGEST BOUNDARIES OF ALL, and leaving
#: them out was the largest hole in this rule (#14969 review round 9). With only the
#: CONNECTIVE words listed, every one of these carried an OPEN claim straight past the
#: `not` in `did not confirm` and measured GREEN:
#:   `… UNVERIFIED. The issue stays OPEN (…)`          — a sentence period
#:   `… UNVERIFIED: the issue stays OPEN (…)`          — a colon
#:   `… UNVERIFIED—the issue stays OPEN (…)`           — a dash with NO surrounding spaces
#:   `… UNVERIFIED however the issue stays OPEN (…)`   — `however`
#: The em dash is `\s*—\s*` precisely because the spaced-only form `\s+—\s+` missed the
#: tight one. `though`/`although`/`since`/`because` join `however` for the same reason
#: `but`/`so` did: each introduces a new assertion.
#: ⛔ A RETRY PROMISE, AND THE TWO WAYS A CLAUSE LIES ABOUT ONE. Module level so the AT,
#: BEFORE and AFTER arms all read ONE definition (#14969 review round 21).
#: ⛔ A FRONTED STATE CLAIM BELONGS TO ITS ARM (#14969 review round 25, P1). Each arm's
#: window began AT its own label, so the passive voice of the same sentence — `the issue
#: is left OPEN by a failure BEFORE the close`, `the state is left UNVERIFIED by a close
#: whose RESPONSE did not confirm it`, `with the state CLOSED, a failure AFTER a close …`
#: — was outside the window and went ungraded, while the pin reported the arm as stating
#: no state at all. Three content-identical rewrites, three reds (measured). The window is
#: therefore widened to include what INTRODUCES the arm. 80 characters is measured, not
#: chosen: a fronted adverbial of this size sits ~20-40 characters before the label.
#: ⛔ AND 80 ALONE IS NOT SAFE (#14969 review round 26, P1): the previous arm's state
#: claim measured 59 characters back, not the 250+ an earlier version of this comment
#: claimed, so a bare lookbehind reached a SIBLING's `CLOSED` and let this arm state
#: `UNVERIFIED` and stay green. The AFTER-close window therefore stops at the previous clause
#: boundary (`)`, `;`, an em dash) — its bound is the boundary and the 80 is only a cap. ⛔ THE
#: OTHER TWO WINDOWS ARE STILL BARE CAPS, and this sentence does not cover them: the BEFORE arm's
#: lookbehind at `start = max(0, _bm.start() - _FRONTING_WINDOW)` and the AT-fronted arm's at
#: `head[0][-_FRONTING_WINDOW:] + at` are 80-char slices with NO boundary. MEASURED on the text
#: those arms actually emit, the AT slice reaches NO state term while the BEFORE slice reaches ONE
#: — `resolved`, the tail of "could not be resolved", cut mid-word so its `not` falls outside the
#: slice. That grades nothing: the BEFORE arm requires `open` in
#: `unnegated_state_terms(text)` and asserts nothing about `resolved`. So nothing passes or fails
#: wrongly on the current prose; the residual is a future false BLOCK, not a bypass. Bounding both
#: the way the AFTER arm is bounded is the durable fix.
_FRONTING_WINDOW = 80

#: ⛔ THE ARM LABELS — ONE DEFINITION EACH (#14969 review round 24, P1). A selector is
#: not a pin on the ARTICLE: `a failure BEFORE a close` and `the close whose RESPONSE did
#: not confirm it` are grammar-only edits of the live text, and pinning `the`/`a` refused
#: them while reporting the arm as unidentifiable (`_AFTER_LABEL` already carried the
#: tolerance; these two were left behind). Module-level because each is used by more than
#: one pin — `_AT_LABEL` is also the segment splitter.
_BEFORE_LABEL = re.compile(
    r"before\s+(?:(?:the|a|any)\s+clos\w*|it\s+clos\w*)", re.I)
_AT_LABEL = re.compile(r"(?:a|the)\s+close\s+(?:whose|that\s+the)", re.I)

_RETRY_PROMISE = re.compile(
    r"(?:next|following|subsequent|later|another)\s+(?:\w+\s+){0,2}"
    r"(?:tick|run|sweep|pass)|wait\s+(?:for|on)\s+the\s+next", re.I)
#: A negation bound to the FAILURE of the retry asserts the retry DOES happen, so it is
#: not a denial — the same rule the file already applies to the record's write.
_COUNTER_NEGATED = re.compile(
    r"\bfail\w*\b[^.;]{0,20}\b(?:to|in)\b|\b(?:avoid|neglect)\w*\b")


def _promises_a_retry(segment: str) -> bool:
    """A retry promise NOT denied in its own clause.

    ⛔ THE DENIAL MUST GOVERN THE RETRY, NOT MERELY SIT NEAR IT (#14969 review rounds 20
    and 21). A bare presence test refused the three correct forms that say what these arms
    must say (`the next tick will not write it either`, `do not wait for the next green
    tick`, `a later sweep cannot write it`), and a bare `_NEGATOR` test then ACCEPTED the
    counter-negations that assert the opposite (`the next green tick will not fail to post
    it`, `a later run cannot avoid writing the note`). So a negator in the clause excuses
    the match only when it is not bound to the retry's own failure verb.
    """
    low = _plain(segment)
    for m in _RETRY_PROMISE.finditer(low):
        start = max((b.end() for b in _CLAUSE_BREAK.finditer(low, 0, m.start())), default=0)
        nxt = _CLAUSE_BREAK.search(low, m.end())
        win = low[start:nxt.start() if nxt else len(low)]
        if _NEGATOR.search(win) and not _COUNTER_NEGATED.search(win):
            continue                      # "will NOT write it": the guidance we want
        return True
    return False


#: ⛔ `instead` IS HERE, NOT IN `_NEGATOR` (#14969 review round 8). It INTRODUCES a new
#: assertion (`no note is recorded; instead the issue stays OPEN`) rather than denying
#: one, so as a negator it excused the OPEN that follows it — the same shape `but` and
#: `so` were moved here for, one word over. ⛔ `nothing` and `rather` STAY negators while
#: they are the only thing keeping two CORRECT forms green (`nothing is closed by it`,
#: `UNVERIFIED rather than OPEN` — both in the decision table above), so when they bind a
#: VERB instead (`nothing prevents the issue staying OPEN`, `we would rather leave the
#: issue OPEN`) they are a STATED RESIDUAL, not a fix: separating a negated verb from the
#: state it fails to deny is parsing, and five rounds of regex refinement in this file
#: each closed one bypass and opened a false block. The trigger to revisit is a state the
#: CODE emits, not a better regex.
#: ⛔ AN ESCAPE CONNECTIVE IS A CLAUSE BOUNDARY. "A negator governs it" is not "a negator
#: is present before it": with the boundary set stopping at `and`, the `not` in `did NOT
#: confirm` (which negates CONFIRM) excused every later state term, so six AT mutants and
#: two SKIP mutants went GREEN — `…did not confirm it leaves the state UNVERIFIED but
#: leaves the ISSUE open…`, `…while the issue stays OPEN…`, `…it closes nothing so the
#: issue remains OPEN`, and three more. `but`/`so`/`which`/`while`/`yet`/`whereas`/
#: `leaving`/`then` begin a NEW assertion and therefore END the denial's reach.
#: Measured: all eight red, and every green in the decision table above stays green.


def unnegated_state_terms(text: str, terms: str = _STATE_TERMS) -> list[str]:
    """Every state TERM in <text> NOT governed by a negator in its own clause."""
    flat = _plain(text)
    out = []
    for m in re.finditer(rf"\b(?:{terms})\b", flat):
        start = max((b.end() for b in _CLAUSE_BREAK.finditer(flat, 0, m.start())),
                    default=0)
        if _NEGATOR.search(flat[start:m.start()]):
            continue                      # a denial, not a claim
        out.append(m.group(0))
    return out


def _reddening_annotations(done: subprocess.CompletedProcess) -> list[str]:
    """Workflow commands in EITHER stream that would annotate a run as an ERROR.

    ⛔ TWO SYNTAXES REACH THE RUNNER, NOT ONE (#14969 review round 22, P2). Modelling
    only `::` is how this helper shared the workflow comment's blind spot. The runner
    tries the legacy form when V2 declines:

        if (!ActionCommand.TryParseV2(input, …) &&
            !ActionCommand.TryParse(input, …)) return false;

    and `ActionCommand.TryParse` finds its prefix ANYWHERE in the line —
    `int prefixIndex = message.IndexOf(Prefix);` with `Prefix = "##["`. So a mid-line
    `##[error]` annotates the run exactly as a leading `::error::` does, and the
    `[ledger]` marker (which only defeats V2) does not stop it. Verified against
    `src/Runner.Common/ActionCommand.cs` and `src/Runner.Worker/ActionCommandManager.cs`.
    """
    offenders: list[str] = []
    for ln in _streams(done).splitlines():
        #: (a peer commit's V2-REGISTRATION model replaced both sides of this hunk; it
        #: subsumes the case-fold fix and grades an UNKNOWN command the same way — kept
        #: whole, not merged, so the two models cannot disagree.)
        # ⛔ THE GATE IS V2 *REGISTRATION*, NOT A `::` PREFIX (#14969 review round 25, P2).
        # `TryProcessCommand` consults the legacy parser only when `TryParseV2` returns
        # FALSE (`ActionCommandManager.cs:70-71`), and `TryParseV2` returns false for an
        # UNREGISTERED name — so `::resume-commands:: ##[error] boom` DOES reach the legacy
        # parser and DOES annotate, while `::notice::see ##[error] usage` does not (one
        # `notice`, `:44`). A `startswith("::")` test conflates those two.
        name = _v2_command_name(ln)
        if name in _V2_REGISTERED:
            # V2 accepted the line, so the legacy parser is never consulted. Only a V2
            # `error` command annotates as an error (`warning`/`notice` do not).
            if name == "error":
                offenders.append(ln)
        elif _legacy_error_at_first_prefix(ln):
            # ⛔ GRADE THE GRAMMAR, NOT A SPELLING (#14969 review round 23, P2).
            # `"##[error]" in ln` matched ONE literal spelling, so narrowing the
            # workflow's substitution to `##[error]` alone left every pin green while a
            # captured `##[ERROR]` — or `##[error file=x;line=3]` — still annotated the
            # green run. The name is matched case-insensitively
            # (`src/Runner.Worker/ActionCommandManager.cs:25`) and may carry properties
            # after a space (`ActionCommand.cs:146-156`), so a substring test is the
            # wrong shape entirely.
            #
            # ⛔ AND IT MUST NOT OVER-RED — THE FALSE-RED DIRECTION IS THE
            # UNACCEPTABLE ONE (#14969 review round 24, P2). Every caller is
            # `assert not _reddening_annotations(…)`, so a shape the runner REJECTS that
            # this helper flags is a pin failing on a CORRECT fix. That is why the
            # legacy test reads only the FIRST prefix (the runner never rescans) and why
            # the V2 arm is gated on `/registration/` rather than on the `::` prefix.
            offenders.append(ln)
    return offenders


def _stub(tmp_path: Path, exit_code: int) -> tuple[Path, Path]:
    """A `gh` that always answers <exit_code> and records its own invocations."""
    stub = tmp_path / "stub"
    stub.mkdir()
    calls = tmp_path / "gh-calls.log"
    gh = stub / "gh"
    gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls}"\nexit {exit_code}\n')
    gh.chmod(0o755)
    return stub, calls


#: A `search/issues` answer with NO machine-authored match — the substrate's own
#: "nothing to resolve" arm (`af_resolve` finds `n` empty and returns 0).
_NO_MATCH_JSON = '{"total_count": 0, "incomplete_results": false, "items": []}'


def _healthy_stub(tmp_path: Path) -> tuple[Path, Path]:
    """A `gh` whose ledger search WORKS and finds nothing, recording its calls.

    A succeeding resolve is the arm the `if [ "$rc" -ne 0 ]` guard must stay silent on;
    without this stub every green-path pin drives a FAILURE, so a fix that warns (or
    skips) unconditionally would pass them all. Measured as a reviewer mutant: a
    `if true;` replacement for that guard left all five original pins green.
    """
    stub = tmp_path / "stub-healthy"
    stub.mkdir()
    calls = tmp_path / "gh-calls-healthy.log"
    gh = stub / "gh"
    gh.write_text("#!/bin/sh\n"
                  f'printf "%s\\n" "$*" >> "{calls}"\n'
                  f"echo '{_NO_MATCH_JSON}'\n"
                  "exit 0\n")
    gh.chmod(0o755)
    return stub, calls


def _partly_failing_stub(tmp_path: Path) -> tuple[Path, Path]:
    """A `gh` that fails ONLY the middle title's ledger search, recording its calls.

    ⛔ THE MIXED OUTCOME IS THE ARM A STICKY `rc` CORRUPTS (#14969 review round 13).
    Every other stub here drives all-fail or all-succeed, so `local errf line;
    rc=${rc:-0}` — which never RESETS the rc between titles — passed all ten pins
    (measured). It makes a SUCCESSFUL resolve warn `the '<title>' ledger could not be
    resolved (exit 1)`: a false statement to the operator, emitted by the one signal a
    green run produces, about a title that was in fact resolved. (`exit 1` is the
    substrate's own `__ERR__` code, `auto-file-issue.sh:361-362`, and is what a sticky rc
    actually reports — quoting the stub's own 7 would name an observable nothing emits.)
    """
    stub = tmp_path / "stub-mixed"
    stub.mkdir()
    calls = tmp_path / "gh-calls-mixed.log"
    gh = stub / "gh"
    gh.write_text("#!/bin/sh\n"
                  f'printf "%s\\n" "$*" >> "{calls}"\n'
                  # the title reaches `gh` URL-ENCODED inside the query, so match the
                  # one word that identifies this title rather than its spaced spelling
                  'case "$*" in *HALF*) exit 7 ;; esac\n'
                  f"echo '{_NO_MATCH_JSON}'\n"
                  "exit 0\n")
    gh.chmod(0o755)
    return stub, calls


class TestAGreenReadingIsNeverReddenedByBookkeeping:
    # ⛔ NO PIN ON THE SUBSTRATE'S DOCSTRING (#13192 review cycle 3). An earlier cut
    # asserted the sentence "a green run must not be reddened by bookkeeping" in
    # `auto-file-issue.sh`. It graded PROSE, in a file this change does not touch:
    # it was green under every mutant of the code under review, and a harmless reword
    # of the rationale would have redded it — the false-block-on-TRUE-prose class this
    # repo already records (`test_ci_selection.py`'s ratio reader). The licence is
    # better carried by BEHAVIOUR, which the pins below do carry — MEASURED on a copy
    # by flipping `af_resolve`'s `__ERR__` arm from `return 1` to `return 0`: the
    # warning-count pin reds AND the not-red pin reds at its warning assertion. ⛔ Not
    # the title-attempt pin, and the earlier cut of this comment claimed the evidence
    # pin would not red either: it did not, because it was satisfied by
    # `af_open_issue`'s own line whenever `af_resolve`'s was silenced — which is why an
    # earlier cut made it name BOTH substrate lines. ⛔ NEITHER of those readings is
    # still current, and the count is deliberately not restated: pins have been ADDED
    # since (the AFTER/BEFORE/AT-the-close partition pins), so re-running the same
    # `__ERR__` experiment now reds MORE than two rows. That is the point of the pins;
    # a number here would be the stale-measurement class this repo keeps recording. The
    # property is what matters: every row reds for a reason it names. ⛔ THAT NAMING WAS ITSELF A PROSE PIN (#13192 review cycle 11):
    # both literals live in `auto-file-issue.sh`, a file this change does not touch,
    # so a harmless reword there redded this pin (MEASURED: renaming
    # "ledger search failed" to "the ledger could not be searched" reds it and
    # nothing else) — the same false-block-on-TRUE-prose class, one level down. The
    # evidence is now pinned STRUCTURALLY, on this diff's own contract (the `[ledger]`
    # marker plus the title), which reds the single-line-silenced mutant for the
    # right reason and cannot be reddened by a reword in another file.

    def test_a_failed_ledger_search_does_not_red_a_green_sweep(self, tmp_path):
        """MEASURED 2026-12-02 (run 46805587529, 03:51Z, `RC: 0` / `VERDICT: AGREE`):

            ##[error]issue search failed — refusing to file a possible duplicate…
            ##[error]ledger search failed — NOT claiming 'CONSENT_TOKEN_SECRET: the
                     consent bridge's key could not be verified (#10488)' is
                     resolved; the issue stays OPEN until a run can see the ledger
            ##[error]Process completed with exit code 1.

        MUTANT that reverts this pin: the three BARE `bash … resolve` calls under
        the runner's `bash -e {0}` — NOT `-eo pipefail`, which is the `shell: bash`
        form this workflow does not ask for (see the module docstring: no `shell:`
        key ⇒ `sh`'s ARG FORMAT with bash's BINARY) — the shape #13192 records and
        this lane OBSERVED on
        runs 46719517881, 46724969035, 46736952639, 46741544690 and 46805587529 (a
        count is not quoted: the list is what was read, and it does not go stale)."""
        stub, _calls = _stub(tmp_path, 1)          # the ledger cannot be read
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode == 0, (
            "a GREEN drift reading was REDDENED by a ledger search failure — the "
            f"exact #13192 shape; rc={done.returncode} out={done.stdout} "
            f"err={done.stderr}")
        # Silent-and-green is the other fail-open direction: the failure must
        # still be VISIBLE on the run page.
        # ⛔ VISIBILITY, not the fd: the runner parses workflow commands from BOTH
        # streams, so grading `stderr` alone false-reds an equivalent fix that warns on
        # stdout (measured as a reviewer mutant) and the message would misdiagnose it as
        # "swallowed".
        # ⛔ A COMMAND NAME IS ORDINAL-IGNORECASE (#14969 review round 26, P1): this was
        # the last case-sensitive PRESENCE test in a file that folds case in every other
        # selector, so a recased `::WARNING::` red it and the diagnostic said the warning
        # was "swallowed" while it sat on the stream in upper case.
        assert any(ln.lstrip().lower().startswith("::warning::")
                   for ln in _streams(done).splitlines()), (
            f"the failed resolve was swallowed instead of warned on: {done.stderr!r}")
        # …and the reason must survive as evidence — pinned on THIS diff's contract,
        # not on the substrate's wording (#13192 review cycle 11). ⛔ NOT the literal
        # "issue search failed"/"ledger search failed": both are strings in
        # `.github/scripts/auto-file-issue.sh:156/:361`, a file this change does not
        # touch, so a reword there reds this pin for no behavioural reason (MEASURED).
        # What IS this diff's contract is the documented `[ledger]` marker and the
        # title it failed on, so that is what is graded — per title, so a mutant that
        # silences only `af_resolve`'s line still reds (the marker line for that title
        # disappears), which is the sibling-evidence hole the prose pin was reaching
        # for. MEASURED: dropping the `[ledger]` marker from both `case` arms reds this
        # and nothing else — the strip alone leaves `::` off the line start, so the
        # marker is the half that nothing else protects.
        # ⛔ STATED RESIDUAL: a mutant that KEEPS a marker line but REPLACES the
        # substrate's text with a synthesised one (`echo "    [ledger] the ledger for
        # '$1' could not be resolved"`) keeps every pin in this class green. Catching
        # it would
        # need this assertion to grade the substrate's WORDING, which is exactly the
        # false-block-on-TRUE-prose pin this file deleted at review cycle 11 — so the
        # gap is the price of the property, taken deliberately. The realistic mutants
        # (marker dropped, marker demoted to a warning, `af_resolve`'s line silenced,
        # stderr swallowed) are all caught; only a wholesale rewrite of the message
        # escapes, and it is visible in the diff that would do it.
        marked = [ln.lstrip() for ln in _streams(done).splitlines()
                  if ln.lstrip().startswith("[ledger]")]
        for title in TITLES:
            assert any(title in ln for ln in marked), (
                f"the ledger diagnostic for {title!r} never reached the log behind "
                f"the documented `[ledger]` marker — an operator reading the run page "
                f"has no reason for the unresolved title; marked={marked!r}")
        # ⛔ THE STRIP IS COSMETIC, AND THIS PINS ITS ONE OBSERVABLE EFFECT (#14969
        # review round 26, P2 — MEASURED). Deleting `${line#::error::}` from the emit left
        # every pin GREEN, because the un-stripped `    [ledger] ::error::…` is inert to
        # BOTH runner parsers (`TryParseV2` needs `::` after its `TrimStart`; the legacy
        # `TryParse` needs `##[`) — so the workflow comment that enumerated it as one of
        # "THREE defences" was a claim no assertion could falsify. Its only effect is on
        # what the LOG prints, which is what this grades: the diagnostic must never be
        # rendered behind a doubled prefix, because that is what a reader sees.
        assert not [ln for ln in _streams(done).splitlines() if "[ledger] ::" in ln], (
            "the ledger diagnostic was printed behind a doubled `::` prefix — the "
            f"`${{line#::error::}}` strip is gone; streams={_streams(done)!r}")
        # ⛔ THE RUNNER'S RULE, NOT `startswith`: `ActionCommand.TryParseV2` does
        # `message = message.TrimStart()` BEFORE matching `::`, so a merely
        # INDENTED line still annotates. This models `lstrip`, which is why an
        # indentation-only "fix" fails here instead of certifying a no-op.
        # ⛔ AND THE RUNNER PARSES STDOUT TOO (a `::warning::` on stdout annotates
        # exactly like one on stderr — the reaper sibling emits its warning that
        # way), so the scan is over BOTH streams: a mutant that marks the line on
        # stderr and ALSO echoes it raw on stdout passed every pin while annotating
        # the green run, which is the surface this fix exists to keep clean.
        offenders = _reddening_annotations(done)
        assert not offenders, (
            f"the substrate's `::error::` annotations still arrive as WORKFLOW "
            f"COMMANDS on a green run (they would annotate it 'Error: … this "
            f"failing run IS the alert'): {offenders}")

    def test_every_title_is_still_attempted_after_one_fails(self, tmp_path):
        """`af_resolve` fail-closes PER TITLE: a short-circuit leaves the other
        two findings' issues OPEN forever, and nothing in the log says so. This
        is the silent direction of the same bug — so it is pinned."""
        stub, calls = _stub(tmp_path, 1)
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode == 0, done.stderr
        log = unquote(calls.read_text(encoding="utf-8")) if calls.is_file() else ""
        for title in TITLES:
            assert title in log, (
                f"the resolve for {title!r} never ran — a failed ledger search "
                f"short-circuited the remaining titles, leaving that finding's "
                f"issue OPEN with no record; gh log={log!r}")

    def test_a_failed_resolve_warns_once_per_title(self, tmp_path):
        stub, _calls = _stub(tmp_path, 1)
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        # ⛔ The runner's own rule again (`TrimStart()` then match), so a DEMOTED
        # warning — `    [ledger] …` instead of an annotation — is not counted as a
        # warning. A substring test would accept it, which leaves the one signal an
        # operator sees unpinned (measured as a reviewer mutant).
        warnings = [ln for ln in _streams(done).splitlines()
                    if ln.lstrip().lower().startswith("::warning::")]
        assert len(warnings) == len(TITLES), (
            f"expected one warning per unresolved title ({len(TITLES)}), got "
            f"{len(warnings)}: {warnings}")

    def test_a_MIXED_resolve_warns_only_for_the_title_that_failed(self, tmp_path):
        """⛔ ONE TITLE FAILING IS NOT ALL OF THEM (#14969 review round 13).

        `rc` is declared INSIDE `resolve_ledger` (`local rc=0 errf line`), so it is per
        title by construction — but no pin exercised a MIXED outcome, and a sticky rc
        (`local errf line; rc=${rc:-0}`) passed all ten (measured). The operator then
        reads `the '<title>' ledger could not be resolved (exit 7)` about a title that
        RESOLVED, on a green run, where the warning is the only signal.
        """
        stub, calls = _partly_failing_stub(tmp_path)
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode == 0, done.stderr
        warnings = [ln for ln in _streams(done).splitlines()
                    if ln.lstrip().lower().startswith("::warning::")]
        assert len(warnings) == 1, (
            f"expected exactly ONE warning (the one title whose search failed), got "
            f"{len(warnings)} — a sticky rc carries a failure onto a title that "
            f"RESOLVED: {warnings}")
        assert "only HALF configured" in warnings[0], (
            f"the warning names a title that RESOLVED, not the one that failed: "
            f"{warnings[0]!r}")
        log = unquote(calls.read_text(encoding="utf-8")) if calls.is_file() else ""
        for title in TITLES:
            assert title in log, (
                f"the resolve for {title!r} never ran; gh log={log!r}")

    def test_the_AFTER_close_arms_name_what_is_actually_wrong(self, tmp_path):
        """⛔ `af_actor_ok` IS REACHED ONLY AFTER THE POST SUCCEEDED.

        `auto-file-issue.sh:393-399`: the resolution comment is POSTed at `:394-395` and
        `af_actor_ok "$resp"` runs at `:399`, so on the write-author exit the note EXISTS
        — the substrate's own "the record is missing" line (`:396`) belongs to the POST
        failure, not to this arm. The warning used to fold both into one clause,
        "the record missing (no resolution NOTE, or a note whose author could not be
        verified)", which contradicts itself: a note whose author could not be verified
        IS a note. The consequence is not cosmetic — the operator is told the record is
        absent, acts on it, and posts a DUPLICATE resolution note onto an already-closed
        issue, while what is actually wrong goes unnamed. The warning is doubly
        load-bearing here because the run stays GREEN, so it is the only signal.

        This is the PIN for that wording (the wording itself landed separately); it
        reds on a revert and on any rewording that loses either arm.
        """
        stub, _calls = _stub(tmp_path, 1)
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode == 0, done.stderr
        # ⛔ A SELECTOR IS NOT A PIN ON THE ARTICLE (#14969 review round 21, P1): the
        # literal `"AFTER a close"` refused the grammatical `AFTER the close` and reported
        # "got 0" warnings — they were present, only the selector missed them, so the
        # diagnostic itself lied (measured: three tests red).
        _AFTER_LABEL = re.compile(r"after\s+(?:(?:the|a)\s+)?close", re.I)
        after = [ln for ln in _streams(done).splitlines()
                 if ln.lstrip().lower().startswith("::warning::") and _AFTER_LABEL.search(_plain(ln))]
        assert len(after) == len(TITLES), (
            f"expected one AFTER-a-close warning per title ({len(TITLES)}), got "
            f"{len(after)}: {after}")
        _am = _AFTER_LABEL.search(_plain(after[0]))
        assert _am is not None, (
            f"the AFTER-close arm is no longer identifiable in the warning: {after[0]!r}")
        text = _plain(after[0])[_am.end():]
        #: ⛔ THE FRONTED STATE MUST NOT CONTRADICT THE ONE THIS ARM OWES (#14969 review
        #: round 27, P2). The negative check below grades the OPEN family, which does not
        #: include `unverified`, so `with the state UNVERIFIED, a failure AFTER a close
        #: leaves it CLOSED …` — a self-contradiction — passed. `unverified` CANNOT be
        #: graded on the whole window: `only its AUTHOR is unverified` is a CORRECT part of
        #: this arm's text, and grading it there would refuse the live warning. It is
        #: graded on the INTRODUCER only, where nothing true says it.
        #: the same window, extended to what introduces the arm — but BOUNDED AT THE
        #: PREVIOUS CLAUSE BOUNDARY (#14969 review round 26, P1). The bare lookbehind
        #: reached the AT arm's own `(if the PATCH landed it is CLOSED …)` 59 characters
        #: back, so this arm's `CLOSED` requirement was satisfied by its SIBLING: the AFTER
        #: arm could state `UNVERIFIED`, or no state at all, and stay green (both
        #: measured). `)`/`;`/`—` are the file's own strong boundaries (`_CLAUSE_BREAK`).
        _pfx = _plain(after[0])[:_am.start()]
        _cut = max(_pfx.rfind(")"), _pfx.rfind(";"), _pfx.rfind("—"))
        _fronting = _pfx[max(_cut + 1, len(_pfx) - _FRONTING_WINDOW):]
        _text_state = _fronting + _plain(after[0])[_am.start():]
        assert not unnegated_state_terms(_fronting, r"unverif\w*|unconfirm\w*|uncertain"), (
            "the clause INTRODUCING the AFTER arm states a different state than the one a "
            "landed close leaves (UNVERIFIED/UNCONFIRMED) — the close LANDED here, so this "
            f"arm may state CLOSED and nothing else: {_fronting!r}")
        # ⛔ AND THE SAME BLACKLIST MUST COVER THE ARM'S OWN BODY, or it is one-directional
        # (#14969 review, P1, MEASURED). The check above grades the INTRODUCER only, and the
        # positive check below accepts `closed` ANYWHERE in the window — so a reword that keeps
        # `closed` in the introducer and states the WRONG state in the body passed:
        #   `… record), and, with the state CLOSED, a failure AFTER a close leaves it
        #    UNVERIFIED with the RECORD defective …`   -> 34 passed, all of them green
        # which is the exact operator mis-description this arm exists to refuse.
        # ⛔ The removal is the ONE legitimate use of `unverified` on this arm and nothing more:
        # the substrate can post a note whose AUTHOR is unproven while the STATE is fine, so
        # `only its AUTHOR is unverified` is true text this pin must not refuse (the same
        # false-block the `resolved` exclusion above records, measured). Every other occurrence
        # is a state claim and is graded.
        # ⛔ THE AFTER ARM MUST NOT CLAIM A STATE EITHER (#14969 review round 18, P1).
        # Every other arm was graded for this — the AT segment, its bracket forms, the
        # skip arm — and the AFTER arm was graded only on its record/remedy families, so
        # `… a failure AFTER a close leaves the issue OPEN until the record is written —
        # either the resolution note was never POSTED … or it exists and only its AUTHOR
        # is unverified` passed all eleven pins (measured). The workflow states the
        # contract it breaks, in its own postmortem: "The STATE is correct in both, so the
        # line must not claim the issue is still open … an earlier wording … folded the
        # refused/unconfirmed close into 'still OPEN' — both mis-describe at least one
        # real exit". The cost is exactly the lost-record path the AT pin exists to stop,
        # one clause over: the operator waits for a close that has already landed, and no
        # later tick ever writes the note.
        # ⛔ THE ALTERNATION, STATED BECAUSE IT IS NOT THE FULL VOCABULARY. TWO FAMILIES
        # ARE EXCLUDED DELIBERATELY, both because on this arm the close DID land and they
        # are therefore TRUE statements the pin must not refuse: `closed|close|closure`,
        # and `resolved` — the substrate posts `✅ **Resolved**`, so `leaves it CLOSED and
        # the finding RESOLVED` is a correct artifact (both measured RED while `resolved`
        # was graded here, which is exactly the false-block class this file exists to
        # prevent). `unresolved` is graded as ITS OWN term, not via `resolved`: `\bresolved\b`
        # cannot match inside `unresolved`, so the term that was supposed to catch the
        # fold-back caught nothing and refused true text instead (measured both ways).
        assert not unnegated_state_terms(
            _text_state, r"open|opened|pending|await\w*|unresolved"), (
            "the AFTER-close clause claims a ledger STATE (OPEN/unresolved) — the close "
            "LANDED here, so the state is correct and only the RECORD is defective; "
            f"'still OPEN' sends the operator to wait for what cannot happen: {text!r}")
        # ⛔ AND THE STATE MUST BE THE ONE THE LANDED CLOSE LEAVES (#14969 review round
        # 13, P1). The negative check above grades the OPEN family; it is blind to a
        # reword that states a DIFFERENT non-CLOSED state, and `unverified` is not in
        # `_STATE_TERMS` at all, so that reword is invisible to every family here.
        # MEASURED at `abc403432e` by rewording the real warning (control: 11 passed):
        #   `… a failure AFTER a close leaves it OPEN with the RECORD defective`       RED
        #   `… a failure AFTER a close leaves it UNVERIFIED with the RECORD defective` 11
        #                                                              PASSED  (missed)
        # This arm is reached only after `#${n} was CLOSED` (`auto-file-issue.sh:396`),
        # so CLOSED is the state it must STATE. The positive half is what closes the
        # gap: the shared predicate, not a third grader.
        # ⛔ THE EXEMPTION IS ON THE CLAIM, NOT ON A PHRASE (#14969 review, P2). The first cut
        # removed the literal `only its AUTHOR is unverified`, so a CORRECT reword that drops one
        # word — `or it exists and its AUTHOR is unverified (write nothing)` — FALSE-BLOCKED
        # (measured: 1 failed). What is exempt is any `unverified` whose SUBJECT is the AUTHOR;
        # a state claim has no such subject and is graded.
        _body_raw = _plain(after[0])[_am.start():]
        _body = re.sub(
            r"(?:its|the)\s+AUTHOR\s+(?:is|cannot be|could not be|remains)\s+unverif\w*", "",
            _body_raw, flags=re.I)
        assert not unnegated_state_terms(_body, r"unverif\w*|unconfirm\w*|uncertain"), (
            "the AFTER-close clause states the state as UNVERIFIED/UNCONFIRMED outside the "
            "one place that is true here (the note EXISTS and only its AUTHOR is unproven) — "
            "the close LANDED, so the STATE is correct and only the RECORD is defective: "
            f"{_body!r}")
        after_state = unnegated_state_terms(_text_state)
        assert "closed" in after_state, (
            "the AFTER-a-close arm no longer states the state a LANDED close leaves "
            f"(CLOSED) — an operator told OPEN/UNVERIFIED waits for a tick that cannot "
            f"come: graded={after_state} text={text!r}")
        # ⛔ NO RETRY PROMISE ON THIS ARM (#14969 review round 19, P1). The close has
        # LANDED, so the next tick's resolve finds no open match and returns without
        # writing anything (`auto-file-issue.sh:368`, "nothing to resolve") — a promise to
        # retry is unperformable, which is exactly what the AT text refuses ("a bare 'it
        # retries' tells an operator to wait for what cannot happen"). Three phrasings of
        # it passed all eleven pins before this line (measured):
        #   `… (the next green tick posts it)`, `… (a later run adds the note)`,
        #   `… (wait for the next green tick to write it)`.
        # ⛔ AND A NEGATED RETRY IS THE GUIDANCE, NOT THE DEFECT (#14969 review round 20,
        # P1). A bare search for the words refused the three correct rewords that say
        # exactly what this arm must say — `(write nothing; the next tick will not write it
        # either)`, `(write nothing; do not wait for the next green tick)`, `(write nothing
        # — a later sweep cannot write it)` — all measured PASS → RED. The denial must be
        # read in the SAME clause as the match, the way `unnegated_state_terms` reads one.
        assert not _promises_a_retry(text), (
            "the AFTER-close clause promises a RETRY — the close already landed, so no "
            "later tick will write the note (the resolve finds nothing open and returns); "
            f"the operator waits forever and the record is never written: {text!r}")
        # ⛔ THE SAME PROMISE ON THE AT ARM (#14969 review round 20, P2): the file's own
        # doctrine is "the retry above applies only when the close did not land", and a
        # blanket `(the next green tick retries the resolve; only if the PATCH landed is it
        # CLOSED …)` passes every AT pin (measured). Negation-aware, so the correct
        # `no later tick writes the record` form stays green.
        _at_pre = _plain(after[0])[:_am.start()]
        _at_m = _AT_LABEL.search(_at_pre)
        assert _at_m, (
            "the AT-the-close clause is no longer identifiable — a missing delimiter "
            f"must RED, never degrade to an empty subject that cannot fail: {_at_pre!r}")
        _at_segment = _at_pre[_at_m.end():]
        assert not _promises_a_retry(_at_segment), (
            "the AT-the-close arm promises a RETRY — the retry applies only when the close "
            f"did NOT land, and this arm is the unconfirmed one: {_at_segment!r}")
        # The class conflation, verbatim as it was: the note that EXISTS is called a
        # missing record in the same breath as the one that does not.
        assert ("record missing (no resolution note, or a note whose author could "
                "not be verified)") not in text, (
            "the AFTER-close clause is back to ONE class: it calls the unattributable-note "
            "arm 'the record missing' although `af_actor_ok` runs only AFTER the POST "
            "succeeded (`auto-file-issue.sh:393-399`), so that note EXISTS — an operator "
            f"acting on this posts a duplicate note: {text!r}")
        # …and BOTH sub-arms must still be named — the one where no note exists AND the
        # one where it does — so the fix cannot drift into 'delete the half that was
        # wrong'. Alternatives are listed because the pin is on the MEANING; a reword
        # inside one family stays green, dropping an arm does not.
        # ⛔ FAMILIES, NOT SPELLINGS (#14969 review round 21, P1). These were three
        # literal tuples, so the plainly-correct `the note is PRESENT`, `the note was not
        # posted` and `post it manually` were REFUSED — by an assertion whose own comment
        # promises that a reword inside one family stays green. A list cannot keep that
        # promise; a pattern can.
        #: ⛔ A UNION, NOT A REPLACEMENT (#14969 review round 22, P1): the pattern that
        #: replaced these tuples DROPPED spellings the tuples accepted (`no resolution
        #: note was ever POSTED`, `the note is already present`, `add nothing`), so a reword that was green became RED. The literals are back
        #: alongside the patterns, and the residual class is declared below rather than
        #: chased: an English synonym set cannot be enumerated, and the file's own rule is
        #: that a false block is the unacceptable side.
        #: ⛔ BOUND TO THE NOTE (#14969 review round 23, P1): the loose arms
        #: `(?:never|not|no)\W+post\w*` matched the PRESENT arm's own REMEDY
        #: (`do NOT post a second note`, the runbook's wording), so a correct clause
        #: tripped the both-arms check and was reported as an arm swap. The denial is
        #: graded only where its object is the note.
        absent = re.compile(
            r"\b(?:resolution\s+)?note\b[^.;]{0,60}?\b(?:never|not|no)\W+"
            r"(?:been\s+)?(?:post|writ|sen[dt]|deliver)\w*"
            r"|(?:never|not|no)\W+(?:been\s+)?(?:post|writ|sen[dt]|deliver)\w*\s+"
            r"(?:a\s+|the\s+)?(?:resolution\s+)?note\b"
            r"|\bno\s+(?:resolution\s+)?note\b|never\s+(?:made\s+it|posted)", re.I)
        present = re.compile(
            r"\b(?:it|the note|a note)\s+(?:already\s+)?(?:exists?|is\s+(?:already\s+)?"
            r"present|is\s+there|present)\b|\bnote\s+(?:exists?|present)\b|"
            r"\bthere\s+is\s+(?:a\s+)?note\b", re.I)
        no_write = re.compile(
            r"(?:write|post|add)\s+nothing|do\s+n(?:o|')t\s+(?:post|add|write)|"
            r"nothing\s+to\s+add|add\s+nothing", re.I)
        _by_hand = re.compile(r"by\s+hand|manual\w*|hand-?writ\w*", re.I)
        # ⛔ Emphasis is stripped before matching (module-level `_plain`): the runbook
        # bolds the load-bearing words (`the note **EXISTS**`), and a pin defeated by a
        # `**` would false-red on a cosmetic edit while still missing a real revert.
        assert absent.search(_plain(text)), (
            f"the no-note half (the POST failed) is no longer named: {text!r}")
        assert present.search(_plain(text)), (
            f"the unattributable-note half is no longer named as a note that EXISTS — "
            f"that is the half an operator must not write a second copy of: {text!r}")
        assert no_write.search(_plain(text)), (
            f"the unattributable-note half lost its remedy (write NOTHING), so the "
            f"operator's only alternative to a duplicate note is guesswork: {text!r}")
        # ⛔ PRESENCE IS NOT PAIRING (#14969 review round 19, P2). The three families
        # above are graded somewhere in the segment, so a swap that keeps every lexeme
        # and switches which ARM owns it passed all eleven pins (measured):
        #   `either the resolution note exists (write it by hand) or it was never POSTED
        #    and only its AUTHOR is unverified (write nothing)`
        # — which tells the operator to hand-write a note that EXISTS (the duplicate this
        # test exists to prevent) and to write nothing where nothing was written. The
        # remedy must sit in the SAME clause as the arm it belongs to, so each arm's
        # family is found and its own remedy alongside it.
        # ⛔ THE SPLIT INCLUDES `or` — the two arms are one sentence joined by it, so a
        # split on punctuation alone kept them in the SAME clause and the swap this check
        # exists for still passed (measured: 11 passed). ⛔ AND AN EM DASH IS NOT A SPLIT
        # POINT (#14969 review round 20, P1): a remedy written as an appositive
        # (`never POSTED — write it by hand — or it exists … — write nothing`) was cut
        # from its own arm and refused, though it gives the same instruction in this
        # warning's own voice. Sentence punctuation and `or` separate the arms; a dash
        # inside one arm does not.
        _clauses = re.split(r"[.;]|\bor\b", _plain(text))
        for _arm, _remedy, _label in ((present, no_write, "note-EXISTS"),
                                      (absent, _by_hand, "no-note")):
            _hit = next((c for c in _clauses if _arm.search(c)), None)
            assert _hit is not None and _remedy.search(_hit), (
                f"the {_label} arm no longer carries ITS OWN remedy — the remedies were "
                f"found somewhere in the clause but not beside the arm they belong to, "
                f"so a swap tells the operator to hand-write a note that already exists "
                f"(the duplicate) or to write nothing where nothing was written: {text!r}")
        # ⛔ AND NO CLAUSE MAY CARRY BOTH ARMS (#14969 review round 21, P1). Dropping the
        # em dash from the split (round 20) let the two arms collapse into ONE clause when
        # joined by a dash and `and`, so a swap passed again (measured). Keeping the dash
        # out of the split AND refusing a clause that holds both families covers both
        # spellings: a dash INSIDE an arm is fine, a dash BETWEEN arms is not.
        assert not any(absent.search(c) and present.search(c) for c in _clauses), (
            f"both record arms are named in ONE clause — an arm swap keeps every word and "
            f"switches which arm owns the remedy: {text!r}")

        #: ⛔ THREE DECLARED MISSES ON THIS ARM, EACH WITH ITS COST (#14969 review round
        #: 21). Stated rather than discovered again, and stated rather than chased: each
        #: needs per-cause binding this pin does not do, and every attempt to add it has
        #: false-blocked a correct reword.
        #:   · BUCKET ORDER. The three arms are located by their own labels, but the
        #:     BEFORE segment still ends at the AT label, so a reorder that puts AFTER
        #:     first is refused. Content-identical, and no operator ever reads it that way.
        #:   · THE BEFORE ARM'S RETRY PROMISE. `a transient search fault is retried by the
        #:     next green tick` is CORRECT there and `a missing token … is cleared by the
        #:     next green tick` is not, and separating them means binding the promise to
        #:     its CAUSE — the same parsing limit this file records for verb-binding
        #:     negators. An appended affirmative retry sentence therefore passes.
        #:   · THE SYNONYM GAP. Every family above is an English word set, and a set
        #:     cannot be closed: `never made it`, `post nothing`, `repair the credential`,
        #:     `a PATCH that PERMISSIONS refused` were each refused until it was added.
        #:     This is the class that makes a FALSE BLOCK the live risk on a reword, and it
        #:     is why every family was widened by UNION rather than replaced — the tuples
        #:     are kept beside the patterns. Closing it needs the workflow to emit a
        #:     structured state the pin can read, not a better regex (the same conclusion
        #:     `_STATE_TERMS` records for the fold-back check).
        #:   · THE BEFORE ARM'S PUNCTUATION. The live text separates the retryable cause from
        #:     the non-retried ones with `;`. Re-punctuating that SAME sentence with
        #:     `, but` / `, and` / `, while` / `, whereas` / `, however` / `, though` /
        #:     `, so` / `, yet` / `, which means` — nine ordinary copy-edits — puts the
        #:     SECOND cause's own denial (`a missing token or gh/jq is NOT`) inside the
        #:     promise's sentence, and the polarity scan then calls a correct warning a
        #:     contradiction (measured, all nine). Declared rather than fixed: the filter
        #:     that would exempt it (a denial whose subject is the arm's own cause) was
        #:     written and MEASURED in round 27, and it let `… next green tick — which will
        #:     not happen` through — a denial of the PROMISE itself, the miss this pin
        #:     exists to catch. One boundary set cannot be both tight enough for the dash
        #:     and loose enough for the coordinator; the same trade the `;` vs `,` note
        #:     above records, and the same trigger to revisit (a state the CODE emits).
        #:   · PRESENCE, NOT EXHAUSTION. A clause ADDED beside the two remedies
        #:     (`the drift reading itself is RED`, `… so no action`) is not refused; only
        #:     the arms' own content is graded.
        # ⛔ THE SAME DEFECT ONE SURFACE OUT: §4.4's table is what the operator actually
        # reads, and a merged row there tells the author-unverified arm to 'add the
        # `Resolved` note by hand' — the duplicate again, this time as a remedy.
        section = ((ROOT / "docs" / "infra-runbook.md").read_text(encoding="utf-8")
                   .split("\n### 4.4 ", 1)[1].split("\n## ", 1)[0])
        author_rows = [ln for ln in section.splitlines()
                       if ln.startswith("|") and "author could not be verified" in ln]
        assert author_rows, (
            "§4.4 no longer gives the author-unverified arm its own row — merged into "
            "the no-note row, it reads as 'add the note by hand'")
        assert all(present.search(_plain(ln)) for ln in author_rows), (
            f"§4.4's author-unverified row no longer says the note EXISTS, although "
            f"`af_actor_ok` runs after the POST: {author_rows}")
        assert not [ln for ln in author_rows if "add the `Resolved` note by hand" in ln], (
            "§4.4 tells the operator to add a `Resolved` note BY HAND on the "
            f"author-unverified arm — the note EXISTS, so that duplicates it: {author_rows}")

    def test_the_BEFORE_close_arm_splits_the_retry_promise(self, tmp_path):
        """⛔ NOT EVERY PRE-CLOSE CAUSE IS CLEARED BY "the next green tick".

        The pre-close bucket is defined to include the exits that happen in
        `auto-file-issue.sh` BEFORE the dedupe search is ever attempted: `GH_TOKEN`
        unset (`af_resolve`) and `gh`/`jq` missing (`af_have_gh`). Those fail
        IDENTICALLY on every tick, so a bare "the next green tick retries" sends an
        operator to wait for a retry that cannot happen — and on a GREEN reading the
        warning is the ONLY signal, so the wrong one leaves the ledger unclosed.

        The same sentence also read "a failure BEFORE a refused close", which EXCLUDES
        the refused close although it IS a pre-close failure with its own OPEN row — so
        the fix names that bucket too. It is NOT filed under "retried" either: a PATCH
        refused on PERMISSIONS (`issues: write` missing) is refused on every tick, and
        `af_close_issue` sends the PATCH's stderr to `/dev/null`, so a 403 is
        indistinguishable from a 5xx and the log will look transient forever. The
        retryable half is the transient SEARCH fault; everything else here needs a
        credential or a tool.

        MUTANT that reverts this pin (MEASURED: GREEN under every pin before this one):
        restore "a failure BEFORE a refused close leaves the issue OPEN (nothing is
        claimed resolved) and the next green tick retries, " — the COUNT assertion reds
        first and reports the arm as absent (it is selected by the label `BEFORE the
        close`, which that spelling no longer carries), then the retry-split assertions
        red once the label is restored. Dropping §4.4's credential caveat reds the
        last one."""
        stub, _calls = _stub(tmp_path, 1)
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode == 0, done.stderr
        # ⛔ THE LABEL IS MATCHED ONCE (#14969 review round 23, P1): this selector was a
        # case-sensitive literal while the arm locator below is `re.I`, so a pure recase
        # of the live label refused all three warnings and reported `got 0` — the same
        # lie this file already records for the sibling arm. One pattern, both uses.
        # (The arm labels are module-level `_BEFORE_LABEL`/`_AT_LABEL`, so this selector
        # and the locator below cannot disagree — #14969 review round 24, P1.)
        before = [ln for ln in _streams(done).splitlines()
                  if ln.lstrip().lower().startswith("::warning::") and _BEFORE_LABEL.search(_plain(ln))]
        assert len(before) == len(TITLES), (
            f"expected one pre-close warning per title ({len(TITLES)}), got "
            f"{len(before)}: {before}")
        # ⛔ Scoped to the PRE-close arm as a SEGMENT, not a `;`-clause: its own
        # parenthetical contains semicolons, so clause-splitting grades only its head
        # (measured — the state and cause claims below then survive on the wrong side).
        low_all = _plain(before[0])
        # ⛔ LABELS, NOT OFFSETS (#14969 review round 21, P1): `find()` on the literal
        # text made these pins depend on the ORDER of the three buckets, so a
        # content-identical reorder was refused (measured) — an ordering requirement no
        # comment declared. Each arm is located by its own label.
        _bm = _BEFORE_LABEL.search(low_all)
        _cm = _AT_LABEL.search(low_all)
        # ⛔ `- _FRONTING_WINDOW`: a state FRONTED before the label belongs to this arm
        # (#14969 review round 25, P1) — `the issue is left OPEN by a failure BEFORE the
        # close …` was ungraded and reported as stating no state (measured).
        start = max(0, _bm.start() - _FRONTING_WINDOW) if _bm else -1
        end = _cm.start() if _cm else -1
        assert start != -1 and end > start, (
            f"the pre-close arm is no longer delimited where this pin reads it: {before[0]!r}")
        text = low_all[start:end]
        assert ("the issue open (nothing is claimed resolved) and the next green "
                "tick retries") not in text, (
            "the pre-close clause is back to ONE retry promise for a bucket that "
            "includes exits no tick can clear (a missing token, or no gh/jq) — that "
            "sends an operator to wait for a retry that cannot happen: "
            f"{before[0]!r}")
        # ⛔ The STATE the bucket leaves, on the surface an operator actually reads: no
        # sibling pin grades this (`§4.4`'s READ row is the runbook, not the warning), and
        # striking "leaves the issue OPEN" left every pin green until this line existed.
        # ⛔ THE CLAIM, NOT THE WORD (#14969 review round 23, P2). A bare
        # `"open" in text` grades the PRESENCE of a state word, so it admits a claim of
        # the OPPOSITE state: `leaves the issue NOT OPEN` kept every pin green
        # (measured), and only a word lacking the substring (`CLOSED`) red it. This file
        # already owns the polarity-aware reader for exactly this, and the AT and AFTER
        # arms use it — the BEFORE arm was the one place it was not applied.
        assert "open" in unnegated_state_terms(text), (
            "the pre-close arm stopped saying what state it leaves the ledger in (or "
            "asserts the INVERSE of it) — an operator cannot tell OPEN from CLOSED: "
            f"{before[0]!r}")
        # ⛔ And the CAUSES by name: "a credential or tool fault" is the abstraction that
        # hides which knob to turn, and dropping the concrete pair stayed green too.
        assert "token" in text and re.search(r"gh\s*(?:/|or|and)\s*jq", text), (
            "the pre-close arm stopped naming the concrete causes no tick can clear "
            f"(no token, no `gh`/`jq`): {before[0]!r}")
        # ⛔ THE CAUSE'S OWN CLAUSE, NOT THE WHOLE ARM (#14969 review round 24, P1).
        # `_RETRY_PROMISE`/`_promises_a_retry` are module level so the AT, BEFORE and
        # AFTER arms read ONE rule, and this arm read a two-literal substring tuple
        # instead — which cannot see polarity: `is retried ON the next green tick` (one
        # preposition, same meaning) FALSE-RED, while `is NOT retried by the next green
        # tick` (the inverse) stayed green.
        # ⛔ AND GRADING THE WHOLE ARM IS NOT THE FIX: `text` spans five clauses, and
        # `_CLAUSE_BREAK` deliberately ends a denial's reach at `;`, `—` and `(` — so
        # `a transient search fault is NOT retried — the next green tick is unrelated to
        # it` satisfied a whole-arm `_promises_a_retry` on the promise in the SECOND
        # clause and kept every pin green (measured). The clause the cause is named in
        # must therefore carry no denial of its own, while the promise may legitimately
        # sit in that clause or the next (`is retried; the next green tick clears it`).
        # ⛔ WORD-ANCHORED (#15023, P1 — MEASURED): the unanchored pattern matched the
        # tail of `research failure`, so a cause that is not the search satisfied this
        # assertion. See `_SEARCH_CAUSE`.
        _cause_at = _search_cause_at(text)
        assert _cause_at != -1, (
            "the retryable half (a transient search fault / error / failure) is no longer "
            f"named: {text!r}")
        _cause_start = max(
            (b.end() for b in _CLAUSE_BREAK.finditer(text, 0, _cause_at)), default=0)
        _cause_next = _CLAUSE_BREAK.search(text, _cause_at)
        _cause = text[_cause_start:_cause_next.start() if _cause_next else len(text)]
        assert _promises_a_retry(text), (
            f"the retryable half (a transient search fault) is no longer named as "
            f"retried: {text!r}")
        assert not _denies_the_retry(_cause), (
            "the retryable half (a transient search fault) is now DENIED its retry, so "
            "the arm tells an operator to wait for something it says will not happen: "
            f"{_cause!r}")
        # ⛔ AND TO THE END OF THE PROMISE'S OWN SENTENCE (#14969 review round 25, P1).
        # The clause above stops at a comma, so a denial attached AFTER the promise is in
        # neither window — measured on the live clause, all of these kept every pin green:
        #   `… retried by the next green tick, which will not happen`
        #   `… retried by the next green tick, unless the search keeps failing`
        #   `… retried by the next green tick, though that will not happen`
        # Each is a coherent single sentence stating the retry will not happen, i.e. the
        # exact false promise this arm exists to refuse. `_CLAUSE_BREAK` is deliberately
        # NOT widened for this: it also bounds the STATE grades, whose decision table is
        # measured against it. A sentence bound does the job without touching them.
        _promise = _RETRY_PROMISE.search(text)
        _sent_start = max(
            (b.end() for b in _SENTENCE_BREAK.finditer(text, 0, _promise.start())),
            default=0)
        _sent_next = _SENTENCE_BREAK.search(text, _promise.end())
        _sentence = text[_sent_start:_sent_next.start() if _sent_next else len(text)]
        assert not _denies_the_retry(_sentence), (
            "the retryable half promises a retry and then DENIES it in the same "
            f"sentence, so the arm tells an operator to wait for nothing: {_sentence!r}")
        # ⛔ The refused PATCH is NAMED, but on the NOT-retried side: a permissions
        # refusal repeats every tick and the substrate discards the HTTP status, so
        # "the next tick retries" would be the same false promise as the token case.
        # ⛔ THE RELATION, NOT THE PHRASING (#14969 review round 22, P1): the literal
        # refused the equally-true `a PATCH that PERMISSIONS refused`.
        assert re.search(r"(?:refus|reject|deni)\w*\b[^.;]{0,24}\bpermission|"
                         r"permissions?\b[^.;]{0,24}\b(?:refus|reject|deni)", text), (
            "the permissions-refused PATCH is no longer named in the pre-close clause — "
            f"it is this workflow's own named hazard (`issues: write`): {text!r}")
        filed_not_retried = ("neither is", "is not either", "nor is", "also cannot",
                             #: ⛔ the AGREEMENT form of the same relation (#14969 review
                             #: round 26, P2): `and so is a PATCH refused on PERMISSIONS`
                             #: says exactly what `and neither is …` says.
                             "so is a patch", "so is the patch")
        assert any(f in text for f in filed_not_retried), (
            "the permissions-refused PATCH is no longer filed with the NON-retried "
            f"causes, so it reads as something to wait out: {text!r}")
        # ⛔ NO "never clear until" MEMBER. It was added for a wording the live text does
        # not carry (`every tick fails` already satisfies this family), and it ADMITS the
        # INVERTED claim: "those never clear until the next green tick retries them"
        # states the retry promise this pin exists to refuse, and passed (measured, 10
        # passed) where the family without it reds. A member that only ever widens is a
        # bypass, not a synonym. ⛔ AND ITS EVIDENCE IS THE ASSERTION BELOW, NOT A LINE
        # NUMBER (#14969 review round 14, P1): this used to cite
        # `consent-key-drift.yml:310`, which was correct when written and went stale in
        # the round-11 diff (`4215b4f8fb`), which added ten comment lines above it — and a
        # stale pointer is a broken pin wherever it is offered as evidence. The claim is
        # "the LIVE warning carries `every tick fails`", and `text` below is that warning
        # after `_plain()`, so the family is graded on the operator-visible prose, without
        # a number to drift. ⛔ NOT on `_script()`: that was tried and measured WRONG in
        # both directions (#14969 review round 15, P2) — it reds the all-caps emphasis this
        # warning's own voice uses (`… fail identically on EVERY tick`), which `_plain`
        # exists to tolerate, and it PASSES when the phrase survives only in a shell
        # comment, which is not the warning at all.
        #: ⛔ A RELATION, NOT A PHRASE (#14969 review round 24, P2 — declared synonym
        #: gap): `every tick fails those the same way` is one word order, so
        #: `those fail identically on each tick` red. The relation is a FAILURE VERB and a
        #: TICK, in either order.
        not_retried = (r"fail\w*[^.;]{0,40}?(?:every|each|any)\s+tick",
                       r"(?:every|each|any)\s+tick[^.;]{0,40}?fail\w*",
                       r"fails?\s+the\s+same\s+way", r"identically[^.;]{0,20}fail\w*")
        assert any(re.search(n, text) for n in not_retried), (
            "the credential/tool half is no longer named as NOT retried — a missing "
            f"token or gh/jq fails on every tick: {text!r}")
        # ⛔ A REPAIR IS A FIX (#14969 review round 22, P1): `repair the credential … until
        # they are repaired` is the same instruction and was refused.
        remedy = ("fix the credential", "restore the credential",
                  "repair the credential", "until they are fixed",
                  "until they are repaired", "until it is fixed",
                  "until it is repaired")
        assert any(r in text for r in remedy), (
            "the non-retried half lost its remedy (the credential/tool must be FIXED, "
            f"not waited on), so 'not retried' is a dead end: {text!r}")

        # ⛔ The same split one surface out: §4.4's READ row is what the operator
        # actually reads, and "nothing — no re-run is needed" alone is the false
        # reassurance this pin exists to refuse.
        section = ((ROOT / "docs" / "infra-runbook.md").read_text(encoding="utf-8")
                   .split("\n### 4.4 ", 1)[1].split("\n## ", 1)[0])
        read_rows = [ln for ln in section.splitlines()
                     if ln.startswith("|") and "could not be READ" in ln]
        assert read_rows, "§4.4 no longer has the ledger-could-not-be-READ row"
        row = _plain(read_rows[0])
        assert "missing token" in row, (
            f"§4.4's READ row no longer names the credential as a cause: {read_rows[0]!r}")
        assert any(n in row for n in not_retried) or "fix that first" in row, (
            "§4.4 tells the operator nothing is needed on a ledger it cannot read, "
            f"including when the cause is a missing token or gh/jq: {read_rows[0]!r}")

    def test_the_named_retryable_cause_is_the_SEARCH_and_no_other_word_ending_in_it(self):
        """⛔ THE CAUSE IS A PROPERTY OF THE SEARCH, SO IT MUST BE ITS OWN WORD (#15023, P1).

        The pre-close arm exists to tell an operator that a transient SEARCH fault is
        retried while a missing credential is not. The pre-fix detector was an UNANCHORED
        `search (?:fault|error|failure)`, which also matches the tail of any word ending
        in `search`:

            a transient research failure is retried by the next green tick

        names the RESEARCH as the retryable cause — and it satisfied the assertion that
        "the retryable half is still named" (MEASURED on the pre-fix pattern at
        `main`: the mutant stayed `40 passed`). An operator reading that clause waits
        for a tick that cannot clear a research failure.

        The leg evaluates the PRE-FIX pattern in-row so it reds where the anchor is
        removed, rather than grading a restatement of the shipped rule.
        """
        #: The pre-fix detector, verbatim. Kept here as the MUTANT, not as the rule.
        _legacy_unanchored = re.compile(r"search (?:fault|error|failure)\b")
        _prose = "a transient research failure is retried by the next green tick"
        assert _legacy_unanchored.search(_prose), (
            "this row no longer describes the pre-fix defect it exists to grade — "
            "the unanchored pattern must match the tail of `research failure`")
        assert _search_cause_at(_prose) == -1, (
            "the retryable cause is matched inside `research failure`, so a cause that "
            f"is not the search satisfies the pin: {_prose!r}")
        # The three causes the arm actually uses, and the synonyms the runbook uses.
        for ok in ("a transient search fault", "a transient search error",
                   "a transient search failure"):
            assert _search_cause_at(ok) != -1, (
                f"the named retryable cause is no longer recognised: {ok!r}")
        # And it must still DISCRIMINATE: an unrelated cause word is not the search.
        for bad in ("a transient search glitch", "a research failure",
                    "the search has stopped"):
            assert _search_cause_at(bad) == -1, (
                f"an unrelated cause satisfies the retryable-cause pin: {bad!r}")

    def test_the_AT_the_close_arm_names_UNVERIFIED_not_still_open(self, tmp_path):
        """⛔ THE THIRD BUCKET — the state this fix was written for, and the one no
        assertion reached (measured as a reviewer mutant: deleting the clause and its
        §4.4 row left both suites green).

        `af_close_issue` distinguishes a PATCH the API *refused* (BEFORE the close, the
        ledger is still OPEN, `it stays OPEN`) from one whose RESPONSE did not confirm
        `state=closed` — and the second is a THIRD state, not "still OPEN": the write may
        have LANDED. If it did, the issue IS closed and `af_resolve` then matches nothing
        open and reports "nothing to resolve" on every later tick, so nobody ever writes
        the resolution note. Folding that into the OPEN bucket — which an earlier wording
        did — is how a lost record reads as "still waiting", and it is the same class of
        error as the AFTER-close conflation one bucket up.

        Pinned on both surfaces an operator reads: the warning (the only signal on a GREEN
        run) and §4.4's row, whose remedy must be "check the issue itself" — NOT "add the
        note by hand" (they may have to, but only once they have CONFIRMED the close
        landed) and not a promise that a tick will fix it.

        ⛔ §4.4 IS ANOTHER FILE'S PROSE, so its pins are on the MEANING, never on one
        lexeme — the convention the sibling pin states verbatim ("a reword inside one
        family stays green, dropping an arm does not"). Measured against the single
        lexemes this file used to carry: `check the issue itself` → `verify the issue's
        state first`, and `unless the refusal is a permissions one` → `unless the token has
        no `issues: write` scope`, both red the file while the row still said exactly the
        right thing — a false block on a CORRECT artifact (third recurrence of the class
        `a538b1c82a` fixed, then `b279573475` re-introduced). The families below accept
        either phrasing; deleting the remedy or the caveat still reds.
        """
        stub, _calls = _stub(tmp_path, 1)
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode == 0, done.stderr
        warns = [ln for ln in _streams(done).splitlines()
                 if ln.lstrip().lower().startswith("::warning::")]
        assert warns, "no warning on the resolve-failure path at all"

        # ⛔ Judged on the AT-the-close CLAUSE, not on the whole string: "unverified"
        # also appears in the AFTER-close author arm, so a string-wide substring test
        # stays green when this clause says "still OPEN" (measured as a reviewer mutant).
        text = _plain(" ".join(warns))
        # ⛔ The AT SEgment: from its own "a close whose" to the AFTER arm's start. A
        # `;`-split instead yields ONE chunk spanning the BEFORE parenthetical, the AT
        # clause and the AFTER clause — so "unverified" was supplied by the AFTER arm's
        # "only its AUTHOR is unverified", and rewording this clause to "OPEN" stayed
        # green (both measured). Segment slicing cannot be cross-satisfied.
        _at_m = _AT_LABEL.search(text)
        assert _at_m, (
            f"the AT-the-close clause is no longer identifiable in the warning: {text!r}")
        head = [text[:_at_m.start()], text[_at_m.end():]]
        # ⛔ THE DELIMITER IS THE WORDS, NOT THE PUNCTUATION (#14969 review round 21,
        # P1): the literal `", and a failure after"` refused a correct em-dash join of the
        # same two clauses, and the message blamed the artifact for a comma.
        # ⛔ THE COORDINATOR IS OPTIONAL (#14969 review round 22, P1): requiring `and`
        # refused a correct `… record) — a failure AFTER the close …` and a `… record); a
        # failure …`, both of which say exactly the same thing.
        tail = re.split(r"[,;.—]?\s*(?:and\s+)?(?:a |the )?failure\s+(?:after|AFTER)\b",
                        head[1], maxsplit=1)
        assert len(tail) == 2, (
            "the AT arm is no longer TERMINATED where this pin reads it — without the "
            "end delimiter `at` silently spans the AFTER arm and every later warning, so "
            f"this pin grades the wrong clause: {head[1]!r}")
        # ⛔ THE NEXT ARM'S FRONTED ADVERBIAL IS NOT THIS ARM'S STATE (#14969 review round
        # 25, P1): in `… , and, with the state CLOSED, a failure AFTER a close …` the
        # fronted `CLOSED` belongs to the AFTER arm but sits BEFORE this arm's end
        # delimiter, so grading it here reported the AT arm as claiming CLOSED (measured).
        # ⛔ THE BOUNDARY SET IS NOT A HAND-LIST (#14969 review, P2): the deleted pattern was
        # `[,;.—]|\.`, which omitted `:`, the second dash and the ellipsis — all of which
        # `_CLAUSE_BREAK` declares boundaries — so a ONE-CHARACTER join of the same fronted state
        # (`: with the state closed`, `– with …`, `… with …`, ` - with …`) red the AT pin on a
        # CORRECT warning (measured, each 1 failed). That is the false-block class this file
        # exists to prevent, one boundary over. ⛔ AND THE FIRST FIX STILL OMITTED `(`, which
        # `_CLAUSE_BREAK` also names — `record) (with the state CLOSED) and a failure AFTER …`
        # FALSE-BLOCKED the same way (measured, 1 failed) — so the set below is the full glyph
        # list, brackets included, and the comment claims only what it is: a mirror of
        # `_CLAUSE_BREAK`'s GLYPHS, which is not derived and must be checked against that rule
        # when either moves.
        _AT_TRIM_BOUND = r"(?:[.;:,]|\s*[\u2014\u2013]\s*|\s+-{1,2}\s|\u2026|[()])"
        at = re.sub(
            _AT_TRIM_BOUND + r"\s*(?:and\s*,?\s*)?(?:with|given)\s+(?:the|its)\s+state\b"
            r"[^.;:,\u2014\u2013\u2026]*$",
            "", tail[0])
        #: ⛔ the AT arm's state claim may be FRONTED before its label (#14969 review
        #: round 25, P1): `the state is left UNVERIFIED by a close whose RESPONSE did not
        #: confirm it` was ungraded (measured). `head[0]` holds the preceding text, and
        #: the bound keeps it clear of the BEFORE arm's own state claim.
        _at_fronted = head[0][-_FRONTING_WINDOW:] + at
        # ⛔ THE MECHANISM, STATED ONCE: remove ONLY a TRUE SUB-CASE GUARD — a
        # conditional that either states no OPEN at all, or states it only after a
        # negator ("if it did not land …"). Everything else is GRADED, never deleted.
        # ⛔ Three earlier forms of this pin each failed a fresh review, and the reason
        # was always the same: they removed or enumerated TEXT instead of grading the
        # CLAIM. Recorded, because each failure is a distinct bypass and the next editor
        # should not re-introduce one:
        #   · `at.split("(", 1)[0]` — blinded the pin to any OPEN claim AFTER a paren,
        #     and made it VACUOUS (a single space) when the clause opened with one.
        #   · removing every paren that OPENS with one of five words — deleted
        #     `(if the PATCH landed the issue stays OPEN)` without reading it, so an
        #     INVERTED conditional was silently discarded.
        #   · an enumerated `folded` tuple — the ordinary phrasings `leaves the ISSUE
        #     open`, `the state remains open`, `still OPEN` were all absent from it and
        #     passed (measured). A spelling list is never the claim.
        # ⛔ ONE NEGATOR VOCABULARY, read by BOTH sides of this pin (#14969 review round
        # 7, CORRECTED at round 9). Round 7 unified the two sides onto a NEW seven-token
        # list — and that was still a SECOND vocabulary: `_NEGATOR` (used by
        # `unnegated_state_terms`) carries twelve tokens (the TEN in `_NEG_GOVERNS` plus
        # `nothing`/`rather` — the previous "eleven" was a prose count of a list nothing
        # recounted), so `cannot`, `can't`, `nothing`,
        # `rather` and `no` reached one side and not the other. Measured consequence: a
        # true sub-case negated with `cannot` (`(if the PATCH cannot land because the
        # token lacks the scope, the issue stays OPEN …)`) had its OPEN graded and
        # FALSE-RED, while the same `cannot` is a perfectly good denial to the other side.
        # There is now no second list: both sides read `_NEGATOR` itself.
        # ⛔ THE PATTERN ONLY LOCATES A CONDITIONAL — it must NOT demand a negator.
        # Requiring one refused a conditional that states only CLOSED
        # (`(if the PATCH landed it is CLOSED)`) and one whose negator sat in the form
        # `nobody ever writes the record` before this vocabulary was unified: both are
        # CORRECT artifacts and both false-RED (measured, three phrasings).
        # `_is_true_sub_case` is the SOLE gate — no OPEN, or OPEN preceded by a negator —
        # and it reads `_NEGATOR` itself, so this pin cannot drift back into two.
        _true_sub_case = re.compile(
            r"\([^()]*\b(?:if|unless|otherwise|where|when)\b[^()]*\)")
        # ⛔ A NEGATOR ANYWHERE IN THE PAREN IS NOT ENOUGH — an OPEN claim can be the
        # ANTECEDENT rather than the consequent. Measured GREEN against the negator-only
        # test: `(if the issue stays OPEN, no tick will retry …)` — it opens with `if`,
        # carries `no`, was removed, and its OPEN claim went with it. The true sub-case
        # states OPEN as the CONSEQUENT of a NEGATED condition (`if it did not land …
        # stays OPEN`); an inverted one presupposes OPEN as the condition.
        # So: a conditional paren may state CLOSED freely (the landed branch), but it may
        # state OPEN only when a negator PRECEDES that OPEN inside the paren.
        # ⛔ AND THE PATTERN MUST NOT DEMAND A NEGATOR ITSELF: it used to, so a conditional
        # that states only CLOSED — `(if the PATCH landed it is CLOSED)` — never matched,
        # was never removed, and RED on the CLOSED it legitimately states. Three correct
        # artifacts were refused (measured). `_is_true_sub_case` is the SOLE gate; the
        # pattern only has to find a conditional, wherever in the paren it starts.
        _OPEN_WORD = re.compile(r"\bopen\b")
        #: THE DELETION GATE's denial vocabulary — the narrow one, for the SCOPE reason
        #: recorded beside `_NEG_GOVERNS`, and the same for its clause boundary.
        _NEG_WORD = re.compile(rf"\b(?:{_NEG_GOVERNS})\b")

        def _is_true_sub_case(paren: str) -> bool:
            low = _plain(paren)
            om = _OPEN_WORD.search(low)
            if om is None:
                return True
            return bool(_NEG_WORD.search(low[:om.start()]))

        # ⛔ A PARENTHESISED GUARD IS NOT A LICENCE TO DELETE THE WHOLE PAREN (#14969
        # review round 11, P1). The substitution that used to stand here decided on the
        # WHOLE region — `" " if _is_true_sub_case(m.group(0)) else m.group(0)` — so a
        # real claim that FOLLOWED the guard but still sat inside the bracket was deleted
        # with it. That is round 9's greedy-delete bypass one bracket over, and it is the
        # bracket the SHIPPED warning actually uses (`(if the PATCH landed it is CLOSED
        # and no later tick writes the record)`), so it is the door a future reword is
        # most likely to walk through. MEASURED at `6bdd0b4fc9` by rewriting the real AT
        # clause of the workflow and running these pins (control: 10 passed):
        #   `… UNVERIFIED (if the PATCH did not land that is a retryable fault; the issue
        #    stays OPEN and no later tick writes the record)`      — 10 PASSED  (missed)
        #   `… UNVERIFIED (if the PATCH did not land that is a retryable fault — the issue
        #    stays OPEN and no later tick writes the record)`      — 10 PASSED  (missed)
        #   the SAME claim outside any paren                          — 1 FAILED  (caught)
        # So the pin whose whole purpose is to refuse `the issue stays OPEN` in the AT
        # clause passed a warning that says exactly that. The fix is the one already
        # applied to the clause form: SPLIT INSIDE THE BRACKET on the same boundaries and
        # delete ONLY the guard, leaving whatever follows it inside the paren graded.
        def _drop_true_sub_case_parens(text: str) -> str:
            def repl(m: re.Match[str]) -> str:
                whole = m.group(0)
                inner = whole[1:-1]                 # the region without its brackets
                cm = _COND_WORD.search(inner)
                if cm is None:
                    return whole
                rest = inner[cm.start():]
                end = _guard_end(rest)      # the SAME terminator as the clause form
                guard, tail = (rest[:end], rest[end:]) if end is not None else (rest, "")
                if not _is_true_sub_case(guard):
                    return whole                    # a real claim: graded, never deleted
                kept = inner[:cm.start()] + tail
                # Keep the tail — it is the part of the bracket the guard did not cover.
                # ⛔ AND KEEP ITS BRACKETS (#14969 review round 12, P1 — a BYPASS).
                # Returning `kept` bare drops the `(` that bounded it, so the PARENT
                # clause's denial governs it again and the claim is excused. MEASURED at
                # `28d172e623be` by rewriting the real AT clause and running this file
                # (control: 11 passed):
                #   `… UNVERIFIED (the ledger may still be OPEN if the response was
                #    truncated and no later tick writes the record)`  — 11 PASSED (missed)
                # The `did not confirm` OUTSIDE the bracket negated the `OPEN` INSIDE it,
                # because `(` is a `_CLAUSE_BREAK` and re-joining the text removed the
                # boundary. Bracketing the remainder restores it without changing which
                # part of the bracket is graded — the guard is still the only text cut.
                return " " if not kept.strip() else f"({kept})"
            return _true_sub_case.sub(repl, text)
        # ⛔ THE SAME GUARD OUTSIDE PARENTHESES (#14969 review round 8). The mechanism
        # above is a PAREN pattern, so the other spellings of the SAME true sub-case were
        # graded on their `CLOSED` and FALSE-RED (measured on ALL FIVE: `;`, an em dash, a
        # period, a comma, a colon). The clause form is adjudicated by the SAME
        # `_is_true_sub_case` rule, so the spellings cannot disagree — which is what "one
        # predicate" has to mean. ⛔ AND THE GUARD IS A SEGMENT, NOT A SEGMENT PREFIX: a
        # conditional may start anywhere in a sentence (`… UNVERIFIED, if the PATCH
        # landed, it is CLOSED …`), and the commas INSIDE it belong to the guard, so the
        # slices are the STRONG boundaries only and the conditional runs from its own word
        # to the next one. Splitting on `,` as well (`round 8` did, and it split the guard
        # down the middle) grades the guard's own tail.
        _COND_WORD = re.compile(r"(?i)\b(?:if|unless|when|where|otherwise)\b")

        # ⛔ AND THE GUARD ENDS WHERE THE NEXT ASSERTION BEGINS (#14969 review round 9,
        # P0). Round 8's slice ran from the conditional to the END of the strong-boundary
        # segment, so a claim separated from the guard by one of `_CLAUSE_BREAK`'s own
        # connectives was deleted with it: `… UNVERIFIED, if the PATCH did not land it is
        # CLOSED, so the issue stays OPEN` measured GREEN (three of those shapes RED at the
        # parent) — a real bypass, and the guard most likely to survive a reword is
        # precisely the one carrying the negator (`did not land`). The guard therefore ends
        # at the first boundary that STARTS an assertion — the strong punctuation and the
        # connectives — and what follows is still graded. ⛔ `and` IS a boundary here and
        # `,` is NOT: the legal guard uses `and` internally (`if the PATCH landed, it is
        # CLOSED and no later tick writes the record`) and what follows it states no state
        # term, while its `,` is INSIDE the guard — splitting there cut the guard in half
        # and graded its own tail (measured, both directions).
        #: …and it reads `_CLAUSE_CONNECTIVES`, the SAME alternation the grading side
        #: uses, plus the bracket (a parenthetical is its own assertion) and minus the
        #: comma. ⛔ THE BARE-COMMA RESIDUAL, STATED WITH ITS COST (#14969 review round 10):
        #: a claim introduced by nothing but a comma is still deleted with the guard before
        #: it — `… if the PATCH did not land it is retried, the issue stays OPEN` measures
        #: GREEN, and that is a MISS, not a decision that the shape is fine. It is left
        #: because the legal guard's own `,` sits INSIDE it (`if the PATCH landed, it is
        #: CLOSED and no later tick writes the record`) and splitting there graded the
        #: guard's own tail — a FALSE BLOCK on the artifact the file exists to protect
        #: (measured, both directions). An em dash, `;`, `:` or any connective CLOSES it;
        #: a connective ABSENT from `_CLAUSE_CONNECTIVES` (`plus`, `thereby`, `whereby`,
        #: `also`, `whilst`) does NOT — that is the same miss, one word over, and the list
        #: is the whole of what closes it. THE SAME MISS APPLIES INSIDE A BRACKET, since
        #: the paren pass reads `_guard_end` too: `(if the PATCH did not land it is
        #: retried, the issue stays OPEN and no later tick writes the record)` measures
        #: GREEN (measured at this head) — one residual, both spellings. ⛔ AND A HEDGE
        #: PARENTHETICAL CAN NOW CARRY THE DENIAL THAT LETS IT THROUGH (#14969 review round
        #: 13): `(if the PATCH landed (it was not a 500), the issue stays OPEN and no later
        #: tick writes the record)` is RED at `6bdd0b4fc9` and GREEN here, because the
        #: `not` inside the bracket that used to END the guard now belongs to it and
        #: `_is_true_sub_case` reads it as the guard's denial. Same class (a comma-
        #: introduced claim deleted with the guard), wider reachable inputs — stated here
        #: rather than discovered again.
        #: ⛔ THE BRACKET HAS THE SAME TRADE, AND ITS COST IS THE MIRROR (#14969 review
        #: round 11). Without `\(` a claim inside a following parenthetical was deleted
        #: (`… retried (the issue stays OPEN) and …`, measured GREEN), so the bracket IS
        #: a boundary; the price is the shape measured at `6bdd0b4fc9` — a conditional
        #: whose OWN parenthetical cut the guard before its consequent and graded
        #: `(if the PATCH landed (as the response would say) it is CLOSED …)` as a claim
        #: (a FALSE BLOCK). `_guard_end` pays neither: a balanced bracket THAT STATES NO
        #: STATE TERM belongs to the guard, and any other bracket — one claiming a state,
        #: or one that never closes — is a boundary.
        _ASSERT_START = re.compile(
            rf"[.;:]|\s*[—–]\s*|\s+-{{1,2}}\s|…|\(|\b(?:{_CLAUSE_CONNECTIVES})\b")

        #: The ones that can CONTINUE an antecedent rather than start an assertion; see
        #: `_guard_end`. They end the guard only after it has stated a state term.
        _GUARD_ANTECEDENT_WORDS = frozenset(
            {"and", "because", "since", "though", "although", "while"})

        def _guard_end(rest: str) -> int | None:
            r"""Where the conditional's own text stops, or `None` if it runs to the end.

            ⛔ A COORDINATOR OR SUBORDINATOR CAN CONTINUE THE ANTECEDENT, and terminating
            the guard on one of them BEFORE the conditional has stated a state term cuts
            the guard off its own consequent and grades that consequent — a FALSE BLOCK
            the paren pass exposed when it stopped deleting the whole bracket:
              `(if the PATCH cannot land because the token lacks scope, the issue stays
               OPEN and no later tick writes the record)`
              — GREEN at `6bdd0b4fc9`, RED at `4215b4f8fb` (measured)
            `and`/`because`/`since`/`though`/`although`/`while` join two parts of a
            CONDITION (`if the PATCH landed and the token has scope, …`), so one of them
            ends the guard only once the guard has ALREADY stated a state term — which is
            what "the conditional's consequent has been said" means. Every other
            connective starts a new assertion and always ends the guard.

            A `\(` that CLOSES inside `rest` and states no STATE TERM opens a parenthetical
            belonging to the conditional (`if the PATCH landed (as the response would say)
            it is CLOSED`), so the scan steps over it and looks for the next boundary. A
            parenthetical that DOES state one is an assertion of its own
            (`… it is retried (the issue stays OPEN) and …`, measured GREEN when this
            stepped over every balanced bracket), and an unclosed `\(` starts a new
            assertion too — both end the guard.
            """
            i = 0
            while True:
                m = _ASSERT_START.search(rest, i)
                if m is None:
                    return None
                word = m.group(0).strip().lower()
                if word in _GUARD_ANTECEDENT_WORDS:
                    # ⛔ A CONNECTIVE'S OWN PART OF THE CONDITION CANNOT STATE AN
                    # UN-NEGATED `open`. `(if the PATCH did not land and the issue stays
                    # OPEN and no later tick writes the record)` read that claim as part
                    # of the ANTECEDENT, where the negator-before-OPEN licence then
                    # excused it: CAUGHT at `4215b4f8fb`, MISSED at `cbdaaadd3b`.
                    # ⛔ THE TEST IS THE PIN'S OWN, NOT A RAW STATE SCAN: a first version
                    # of this rule scanned the segment with `_STATE_TERMS` and therefore
                    # REFUSED five correct wordings of the clause it protects —
                    # `landed and nothing is pending`, `landed and the issue is not OPEN`,
                    # `landed and the ledger resolved`, `landed and the issue is CLOSED`,
                    # `has scope and the issue stays closed` (all GREEN at the parent,
                    # all RED — measured). `_is_true_sub_case` is exactly "no OPEN, or
                    # OPEN behind a negator", so a CLOSED branch and a denial stay green
                    # while a claim cuts the guard.
                    # …and it applies to EVERY antecedent word, not only `and`: the
                    # subordinator spelling of the same swallowed claim
                    # (`… was not confirmed while the issue stays OPEN`) was MISSED by the
                    # coordinator-only version, for the same reason.
                    # ⛔ THE TEST IS THE PIN'S OWN, AND ONLY THE SEGMENT'S (#14969 review
                    # round 17). ⛔ THE PRE-CHECK THIS REPLACED WAS REDUNDANT FOR THE FIVE
                    # LANDED-CASE SHAPES IT WAS CREDITED WITH, AND ITS REMOVAL IS PINNED
                    # BY THE ROW BELOW — the first version of this
                    # comment claimed the deletion closed five landed-case false blocks,
                    # and that was FALSIFIED: those were the SEGMENT test scanning raw
                    # `_STATE_TERMS`, already fixed before this commit (measured across six
                    # heads). The pre-check could not fire on them at all — the text before
                    # its `and` holds no state term. What it DID refuse is the degenerate
                    # `(if the PATCH landed the issue is CLOSED and it is CLOSED)`
                    # (`['closed']` with it, `[]` without), and that is the row that keeps
                    # this deletion from being reverted silently.
                    # `_is_true_sub_case` reads `_plain()` first, so `_OPEN_` emphasis no
                    # longer defeats it either (it did at the raw `_STATE_TERMS` scan this
                    # replaced, measured).
                    # ⛔ `seg.split(",", 1)[0]` STAYS, and the cost is the DECLARED comma
                    # miss one connective over: `(… did not land and the retry is cheap,
                    # the issue stays OPEN …)` measures GREEN. Removing it closes that row
                    # and RE-OPENS a false block on the shape the licence exists for —
                    # `cannot land BECAUSE the token lacks scope, the issue stays OPEN`,
                    # whose segment (`… the token lacks scope, the issue stays OPEN`) is
                    # then read as a claim (measured: `[]` → `['open']`). A refused
                    # correct artifact is the failure class this file exists to prevent,
                    # so the comma truncation is the side to keep, and the miss it buys is
                    # already stated with its cost above.
                    nxt = _ASSERT_START.search(rest, m.end())
                    seg = rest[m.end():nxt.start() if nxt else len(rest)]
                    if not _is_true_sub_case(seg.split(",", 1)[0]):
                        return m.start()     # it claims OPEN: not the guard's
                    i = m.end()              # still inside the antecedent
                    continue
                if m.group(0) == "(":
                    depth = 0
                    for j in range(m.start(), len(rest)):
                        depth += {"(": 1, ")": -1}.get(rest[j], 0)
                        if depth == 0:
                            break
                    else:
                        return m.start()     # never closes: a new assertion
                    # ⛔ THE PRICE OF ASKING THE PIN'S OWN TEST HERE, STATED (#14969
                    # review round 17, P2): `_is_true_sub_case` reasons about `open`
                    # ALONE, so a nested bracket stating a DIFFERENT state term no longer
                    # ends the guard — `(if the PATCH landed (the issue is CLOSED) and …)`
                    # went from `['closed']` to `[]` here. Same class as the residual
                    # declared beside `_is_true_sub_case`, now reachable one bracket in;
                    # what it buys is that `_OPEN_` emphasis can no longer defeat this
                    # check (both directions measured).
                    if not _is_true_sub_case(rest[m.start():j + 1]):
                        return m.start()     # it claims OPEN: not the guard's
                    i = j + 1                # a hedge inside the guard
                    continue
                return m.start()


        def _drop_conditional_clauses(text: str) -> str:
            out = []
            for i, seg in enumerate(re.split(r"([.;:]|\s*—\s*)", text)):
                if i % 2:                      # the delimiter itself
                    out.append(seg)
                    continue
                m = _COND_WORD.search(seg)
                if not m:
                    out.append(seg)
                    continue
                rest = seg[m.start():]
                end = _guard_end(rest)
                guard, tail = (rest[:end], rest[end:]) if end is not None else (rest, "")
                out.append(seg[:m.start()] + ("" if _is_true_sub_case(guard) else guard) + tail)
            return "".join(out)

        def _unguard(text: str) -> str:
            """The COMPOSITION the pin below reads, named so it can itself be graded.

            ⛔ THE WIRING WAS UNGRADED (#14969 review round 26, P2). Each pass was graded
            by the rule table, but the ORDER between them was not:
            `unguarded = _unguard(_at_fronted)` -> `unguarded = _at_fronted` left every
            pin GREEN, and with the paren pass gone a TRUE-sub-case paren followed by an
            OPEN claim is swallowed whole by the clause pass (it then sees the bracket
            still present and deletes through it).
            ⛔ THAT WAS STILL TRUE AFTER THE FIRST CUT OF THIS FIX, and round 27 measured
            it (#14969 review round 27, P2 — MEASURED): the call-site mutant stayed GREEN
            because a second, REDUNDANT `unguarded = _drop_conditional_clauses(unguarded)`
            line re-applied the clause pass that this function had ALREADY applied, so
            removing either one alone was invisible. Both the call site's dependence and
            that redundant line are pinned now — the redundant line is deleted, and the
            call-site mutant reds `test_the_AT_the_close_arm_names_UNVERIFIED_not_still_open`
            (35 -> 34 passed) instead of passing silently.
            """
            return _drop_conditional_clauses(_drop_true_sub_case_parens(text))

        # The paren pass runs HERE, after `_COND_WORD`/`_ASSERT_START` exist: it reuses
        # the same boundaries as the clause pass, so the bracket and the clause forms
        # cannot disagree — the same reason both read `_CLAUSE_CONNECTIVES`.
        #: ⛔ graded on the window that includes what INTRODUCES the arm, so a FRONTED
        #: state claim is graded (#14969 review round 25, P1 — see `_FRONTING_WINDOW`)
        unguarded = _unguard(_at_fronted)
        # ⛔ THE RULE TABLE, EXECUTED (#14969 review round 13). Every trade recorded in
        # this file used to be established by a HAND run that nothing re-executed: putting
        # the parent's `_ASSERT_START.search(rest)` back in place of `_guard_end` (re-
        # introducing the false block it exists to fix), and deleting the state-term check
        # (`re-opening the claim-inside-a-following-parenthetical bypass`), BOTH left
        # every pin GREEN (measured). A comment that says "measured" is not a pin; this table
        # is the same measurement, executable, driving the REAL helpers in the direction
        # each one is supposed to grade.
        for _shape, _expected in (
            # FALSE BLOCKS the two rules exist to prevent: no term may survive
            ("(if the PATCH cannot land because the token lacks scope, the issue stays "
             "OPEN and no later tick writes the record)", []),
            ("(if the PATCH landed and the token has scope, it is CLOSED and no later "
             "tick writes the record)", []),
            ("(if the PATCH landed (as the response would say) it is CLOSED and no "
             "later tick writes the record)", []),
            # BYPASSES: the claim is separated from the guard and must be graded
            ("if the PATCH did not land it is CLOSED, so the issue stays OPEN", ["open"]),
            ("if the PATCH did not land it is CLOSED and the issue stays OPEN", ["open"]),
            ("if the PATCH did not land it is retried (no later tick writes the record), "
             "leaving the issue OPEN", ["open"]),
            ("if the PATCH did not land it is retried (the issue stays OPEN) and no "
             "later tick writes the record", ["open"]),
            ("if the PATCH landed nothing is recorded and the issue stays OPEN and no "
             "later tick writes the record", ["open"]),
            ("; if the PATCH did not land it is retried, thus the issue stays OPEN and "
             "no later tick writes the record", ["open"]),
            # the coordinator-antecedent licence is not a licence to DELETE a claim
            ("(if the PATCH did not land and the issue stays OPEN and no later tick "
             "writes the record)", ["open"]),
            ("if the PATCH did not land and the issue stays OPEN and no later tick "
             "writes the record", ["open"]),
            # …while a landed-case guard may state CLOSED, joined by `and` or not
            ("(if the PATCH landed and it is CLOSED, no later tick writes the record)", []),
            ("(if the PATCH landed and the issue was closed, no later tick writes the "
             "record)", []),
            # …and what the PRE-CHECK (deleted above) uniquely refused, so that deletion
            # is falsifiable: `['closed']` with it restored, `[]` at this head. (This row
            # used to duplicate row 1 byte-for-byte, which pinned nothing.)
            ("(if the PATCH landed the issue is CLOSED and it is CLOSED)", []),
            # THE DECLARED COMMA MISS, EXECUTABLE — it grades `[]`, and that is the
            # point: the row does not claim the pin is right, it pins WHICH trade was
            # chosen. Drop `seg.split(",", 1)[0]` and it reds (`['open']`), so the next
            # editor learns the cost from a failure instead of from a comment.
            ("(if the PATCH did not land and the retry is cheap, the issue stays OPEN "
             "and no later tick writes the record)", []),
        ):
            _graded = unnegated_state_terms(
                _drop_conditional_clauses(_drop_true_sub_case_parens(_shape)))
            assert _graded == _expected, (
                f"the conditional-guard rule changed — {_shape!r} graded {_graded}, "
                f"expected {_expected}; the comments above claim both directions")
        # ⛔ THE SECOND `_drop_conditional_clauses` PASS THAT USED TO SIT HERE IS GONE
        # (#14969 review round 27, P2 — MEASURED). `_unguard` already applies the clause
        # pass, so re-applying it here made BOTH the redundant line and the call site's
        # dependence on `_unguard` individually invisible: deleting either left 35 passed.
        # With it removed, the call-site composition is observable — `unguarded =
        # _at_fronted` now reds the AT-arm row (35 -> 34). `_unguard` is the one place the
        # order is stated, which is what the docstring above claims.
        # ⛔ The STATE claim must SURVIVE OUTSIDE every paren. A clause whose only
        # `UNVERIFIED` lives inside a conditional states no state at all: wrapping the
        # whole clause in one such paren left `unguarded` a single space and every later
        # assertion satisfied vacuously (measured GREEN).
        # Alternatives, not one spelling: UNCONFIRMED is the same state under another
        # name and must not red a true warning (a synonym reword did, measured) — the
        # SLICE above is what makes this assertion falsifiable, not the exact word.
        # ⛔ THE STATE, WITH ITS NEGATED SPELLINGS (#14969 review round 21, P1): the
        # two-element tuple refused `leaves its state NOT CONFIRMED` and `UNCERTAIN`,
        # which state exactly what this clause states — the false-block-on-a-correct-
        # artifact class, in the assertion whose own comment promised alternatives.
        # ⛔ AND NOT SATISFIED BY THE CLAUSE'S OWN OPENING WORDS (#14969 review round 22,
        # P2): the alternative `(?:not|never) confirm` matched the AT arm's own
        # `a close whose RESPONSE did not confirm it`, so deleting the STATE word outright
        # still passed (measured). The state is graded on its own lexemes only.
        _AT_STATE = re.compile(
            r"un(?:verified|confirmed|certain|known|determined|proven|clear|decided)"
            r"|\bnot\s+confirmed\b", re.I)
        assert _AT_STATE.search(unguarded), (
            "the AT-the-close response no longer STATES unverified/unconfirmed in its "
            f"own clause (only inside a conditional paren, or not at all): {at!r}")
        # ⛔ THE STATE WORD, via the shared predicate. After the true sub-case is
        # removed, ANY un-negated state term left in the main clause IS the clause
        # asserting a state it did not observe — whatever the subject, adverb or verb
        # around it. `UNVERIFIED, not OPEN` is a DENIAL of OPEN and stays green; the true
        # sub-case's own `CLOSED` sits inside the removed guard and stays green.
        # (This was `assert "open" not in unguarded and "closed" not in unguarded`, which
        # refused the natural repair `UNVERIFIED, not OPEN` — the false-block-on-a-
        # correct-artifact class this file records twice — and missed every inflection:
        # `has yet to close`, `awaits closure`. Both directions are measured.)
        assert not unnegated_state_terms(unguarded), (
            "the AT-the-close state is described as OPEN/CLOSED again outside the TRUE "
            f"conditional sub-case: {at!r}")
        # ⛔ THE BRACKET FORM OF THE SAME BYPASS, PINNED (#14969 review round 11, P1).
        # The paren pass used to decide on the WHOLE bracket, so a claim that FOLLOWED
        # the guard but still sat inside it was deleted with it and never graded. Both
        # shapes below were MEASURED GREEN at `6bdd0b4fc9`: rewriting the real AT clause
        # to each of them left the pin set at `10 passed`, while the IDENTICAL claim
        # outside the bracket correctly red. They are graded through the SAME chain the
        # assertion above uses — not a second predicate — so a future reword cannot
        # re-open this door without reddening this list.
        for shape, want_claim in (
            ("(if the PATCH did not land that is a retryable fault; the issue stays "
             "OPEN and no later tick writes the record)", True),
            ("(if the PATCH did not land that is a retryable fault — the issue stays "
             "OPEN and no later tick writes the record)", True),
            # ⛔ THE OTHER DASHES, PINNED HERE TOO (#14969 review round 13, P1).
            # `_ASSERT_START` (in `_guard_end`) had the same em-dash-only gap as
            # `_CLAUSE_BREAK`, and a claim joined to the guard by an en dash, a spaced
            # hyphen, a doubled hyphen or an ellipsis was read as part of the guard's
            # own segment instead of a new assertion. These rows red the mutant that
            # reverts `_ASSERT_START` alone (measured: 1 failed, 12 passed).
            ("(if the PATCH did not land that is a retryable fault – the issue stays "
             "OPEN and no later tick writes the record)", True),
            ("(if the PATCH did not land that is a retryable fault - the issue stays "
             "OPEN and no later tick writes the record)", True),
            ("(if the PATCH did not land that is a retryable fault -- the issue stays "
             "OPEN and no later tick writes the record)", True),
            ("(if the PATCH did not land that is a retryable fault… the issue stays "
             "OPEN and no later tick writes the record)", True),
            # The TRUE sub-case, which must stay GREEN — otherwise this pin blocks the
            # very artifact the file exists to protect.
            ("(if the PATCH landed it is CLOSED and no later tick writes the record)",
             False),
            # ⛔ THE COMPOSITION, on the one shape that discriminates it: a TRUE-sub-case
            # paren FOLLOWED BY a claim OUTSIDE it. With the paren pass un-wired the clause
            # pass still sees the bracket and deletes through it, swallowing the trailing
            # OPEN claim — so this row is what reds when `_unguard` loses its first pass
            # (#14969 review round 26, P2).
            ("(if the PATCH landed it is CLOSED and no later tick writes the record), "
             "the ledger may still be OPEN", True),
        ):
            seen = _unguard(shape)
            assert bool(unnegated_state_terms(seen)) is want_claim, (
                "a claim sitting INSIDE a bracket is deleted with the guard before it "
                "— the bracket form of the greedy-delete bypass, or its over-block "
                f"twin: {shape!r} -> {seen!r}")
        # ⛔ DISCLOSED RESIDUAL, MEASURED (#14969 review round 11). `_is_true_sub_case`
        # reasons about `open` ALONE — the state the AT clause must not assert. A guard
        # whose consequent states a DIFFERENT state term is still deleted whole, so
        #   `(when the ledger lagged the record is PENDING a manual re-read and no later
        #    tick writes the record)`
        # measures GREEN at this head. Closing it means teaching the deletion gate the
        # full `_STATE_TERMS` vocabulary, which is a predicate change that can false-RED
        # the CLOSED branch the landed-case guard legitimately states — so it is recorded
        # here as a KNOWN MISS with its shape, not silently widened, exactly as the
        # bare-comma residual above is recorded.
        # The CONSEQUENCE is what sends the operator to the issue itself. Graded on
        # MEANING (alternatives), because a synonym reword must not red a true pin —
        # `no later tick writes the record` → `no subsequent tick …` did (measured).
        # ⛔ STRUCTURAL, not a list of spellings: the claim is "no future run writes this
        # record", and a passive reword ("the record will never be written by a later
        # tick") carries it while matching no literal — measured as a false red.
        # ⛔ BOUND, not three INDEPENDENT tokens: `never` in a sentence about something
        # else plus the words "write" and "record" anywhere in the clause satisfied the
        # token test — including a warning that said a later tick DOES write the record
        # and "never bother checking it" (measured GREEN). The negation must bind the
        # write, and the write must be the record's.
        # ⛔ AND THE WRITE IS NOT ITSELF NEGATED. A negator bound to a verb that negates
        # the write says the OPPOSITE: `no later tick can avoid writing the record` and
        # `no later tick fails to write the record` both assert the record IS written, and
        # both passed the shape above (measured GREEN, at two heads).
        _COUNTER_NEGATED_WRITE = re.compile(r"\b(avoid\w*|fail\w*\s+to|neglect\w*)\b")
        consequence = re.search(
            r"(?:no later|no subsequent)\s+\S+(?:\s+\S+)?[^.;]{0,24}?\bwrit\w*\b[^.;]{0,24}?\brecord\b"
            r"|never\s+be\s+written\s+by\s+a\s+(?:later|subsequent)\s+tick"
            r"|(?:nobody|no one)\s+(?:ever\s+)?writ\w*[^.;]{0,24}?\brecord\b", at)
        assert consequence and not _COUNTER_NEGATED_WRITE.search(
            at[consequence.start():consequence.end()]), (
            "the AT-the-close clause stopped saying the record is never written by a "
            f"later tick — the reason an operator must check the issue itself: {at!r}")

        section = ((ROOT / "docs" / "infra-runbook.md").read_text(encoding="utf-8")
                   .split("\n### 4.4 ", 1)[1].split("\n## ", 1)[0])
        rows = [ln for ln in section.splitlines() if ln.startswith("|")]
        unverified = [ln for ln in rows if "unverified" in _plain(ln)]
        assert unverified, (
            "§4.4 lost the UNVERIFIED row — the only place an operator is told to "
            "CHECK the issue before acting on a close whose response did not confirm it")
        # ⛔ REMEDY FAMILY, not a lexeme (see the docstring). Every member names THE
        # ISSUE, so the author-unverified row's "check that the note is the one you
        # expect" cannot satisfy it — the assertion can only be met by the AT-the-close
        # row telling the operator to establish the issue's actual state.
        check_issue = ("check the issue", "verify the issue", "confirm the issue",
                       "inspect the issue", "look at the issue", "check its state",
                       "the issue's state", "whether it is closed")
        assert any(any(_plain(c) in _plain(ln) for c in check_issue)
                   for ln in unverified), (
            "§4.4's UNVERIFIED row lost its remedy — the operator is no longer told to "
            "establish the issue's ACTUAL state before acting on a close whose response "
            f"did not confirm it (so 'still waiting' reads as 'nothing to do'): {unverified}")
        assert not [ln for ln in unverified if "still open" in _plain(ln)], (
            f"§4.4 files the AT-the-close state as still OPEN again: {unverified}")

        # …and the sibling row the same table needs, because a permissions-class refusal
        # is this workflow's own named hazard and the substrate hides its HTTP status.
        refused = [ln for ln in rows if "refused" in _plain(ln)]
        assert refused, f"§4.4 lost the refused-PATCH row: {rows}"
        # ⛔ Same convention one row down: the row's CLAIM is "a refusal on the GRANT is
        # not a tick you can wait for", so either a permissions-class word or the grant
        # itself expresses it. Measured: the single lexeme `permission` red the row when
        # it was reworded to the equally-true `unless the token has no `issues: write`
        # scope`; deleting the caveat leaves `the next green tick retries` and reds.
        credential = ("permission", "issues: write", "scope", "grant", "credential",
                      "authoriz", "403", "token without", "token has no")
        assert any(any(_plain(c) in _plain(ln) for c in credential) for ln in refused), (
            "§4.4's refused-PATCH row no longer names the CREDENTIAL side of a refusal — "
            "a token without `issues: write` is refused identically on EVERY tick and the "
            "substrate discards the PATCH's HTTP status, so a row that only promises a "
            f"retry sends the operator to wait for what cannot happen: {refused}")

    def test_a_TEMP_FILE_FAILURE_still_leaves_a_green_reading_green(self, tmp_path):
        """⛔ The fix's OWN new arm, pinned: `mktemp` is a bare command under the
        runner's `-e`, so a full/unwritable `$TMPDIR` would redden the green reading
        the skip arm protects — the #13192 class arriving through its own fix. The
        guard therefore SKIPS the resolve with a warning (`fail-closed`: a skipped
        resolve closes nothing).

        Discriminating: with the guard replaced by a bare `errf="$(mktemp)"`, this
        step exits 1 here (measured: `mktemp: failed to create file via template …`) —
        and so does `test_a_BROKEN_LOG_STREAM_still_leaves_a_green_reading_green`, which
        drives the same unusable-`$TMPDIR` shape (measured: 2 failed, 35 passed). This pin
        is therefore NOT the only killer of that mutant; an earlier cut of this docstring
        claimed it was (round 31, P2)."""
        stub, _calls = _stub(tmp_path, 1)
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
            "TMPDIR": str(tmp_path / "no-such-dir"),
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode == 0, (
            f"an unusable $TMPDIR REDDENED a green reading — the exact #13192 class, "
            f"arriving through the fix's own temp file; rc={done.returncode} "
            f"err={done.stderr!r}")
        skipped = [ln for ln in _streams(done).splitlines()
                   if ln.lstrip().lower().startswith("::warning::") and "could not create a temp file" in ln]
        assert len(skipped) == len(TITLES), (
            f"expected one skip warning per title ({len(TITLES)}), got {len(skipped)}: "
            f"{skipped}")

        # ⛔ THE GREEN-RUN CONTRACT ITSELF, on this arm too: a `::error::` annotation makes
        # the RUN an error even though the step exits 0, and this arm is where a future
        # edit would naturally reach for one ("the temp file could not be created" IS an
        # error). Three `::error::` lines here kept every pin green until this assertion.
        assert not _reddening_annotations(done), (
            "the skip arm emitted an ERROR annotation on a GREEN reading — the reader "
            f"sees a failed run for a bookkeeping skip: {_streams(done)!r}")
        # ⛔ §4.4 tells an operator that NO `[ledger]` line means the resolve never
        # reached the substrate. That is only true if this arm really emits none (with a
        # `[ledger]` line added, the pre-delta file stayed GREEN — measured, so this is
        # the half that discriminates), and only useful if the warning does not claim a
        # ledger STATE the substrate never observed.
        text = _streams(done)
        assert "[ledger]" not in text, (
            "the skip arm emitted a `[ledger]` line, which §4.4 reads as 'the "
            f"substrate ran and named a cause': {text!r}")
        skip_warns = [ln for ln in text.splitlines()
                      if ln.lstrip().lower().startswith("::warning::")]
        # ⛔ THE SHARED PREDICATE, not a third bespoke regex (see its decision table at
        # the top of this file) — with ONE term added, and the addition is the point:
        # `unverified` is refused here because the skip arm never reached the substrate,
        # so it cannot have verified anything either way. The ad-hoc scan this replaced
        # refused it; a term list copied verbatim from `_STATE_TERMS` (which never carried
        # it) would have silently dropped that strength while the comment said it was kept.
        _SKIP_FORBIDDEN_TERMS = r"open|opened|closed|close|closure|resolved|pending|await\w*|unverified"
        assert not [ln for ln in skip_warns
                    if unnegated_state_terms(ln, _SKIP_FORBIDDEN_TERMS)], (
            "the skip warning claims a ledger STATE (OPEN/CLOSED/UNVERIFIED) for an arm "
            f"that never reached the substrate: {skip_warns}")

    def test_a_BROKEN_LOG_STREAM_still_leaves_a_green_reading_green(self, tmp_path):
        r"""⛔ EVERY `>&2` ON THIS PATH CARRIES ITS OWN GUARD, AND THIS IS THE PIN.

        The `mktemp` skip arm, the emit loop and the per-title warning are each a bare write to
        stderr on the GREEN arm, and the runner's `-e` applies inside an `if` BODY as well as at
        top level. So each of the three needs its own `|| true`: without it a log stream that
        cannot accept a write aborts the step before `return 0`, and a GREEN reading goes red on
        bookkeeping — the #13192 class arriving through the fix's own warning. MEASURED at
        `7901daa0`: the three guards are present in the workflow and NOTHING in this file could
        see them (deleting any one of them left this suite green), which is the gap this pin
        closes (#14969 review round 29, P2).

        Both broken-stream shapes are driven because they fail differently: `/dev/full` accepts the
        fd but every WRITE fails (ENOSPC); a closed fd 2 accepts no write at all (EBADF). And both
        are driven with a WORKING and an UNUSABLE `$TMPDIR`, because the `mktemp`-failure warning is
        only reachable when `mktemp` itself fails — with only the working-`$TMPDIR` shapes, deleting
        that warning's guard left the whole suite green (measured).

        MUTANT that reverts the fix: drop any ONE of the three `|| true` guards on this path
        (`done < "$errf" || true`, the `mktemp`-failure warning, the per-title warning) — this pin
        then exits 1. ⛔ NOT ALONE, AND AN EARLIER CUT OF THIS DOCSTRING SAID IT WAS (round 31, P2;
        the same false-exclusivity class as the two docstrings corrected beside it —
        no line numbers here, because they drift and that is this file's own rule): dropping `done < "$errf" || true` reds
        THIS pin AND `test_a_broken_log_stream_cannot_abort_the_green_arm` (2 failed, 35 passed);
        dropping the per-title warning's guard does the same (2 failed, 35 passed); dropping the
        `mktemp`-failure warning's guard reds THIS pin alone (1 failed, 36 passed).
        """
        stub, _calls = _stub(tmp_path, 1)
        base = {k: v for k, v in os.environ.items()
                if not k.startswith(("GH_", "GITHUB_", "RC", "VERDICT"))}
        env = {**base, "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
               "PATH": f"{stub}:{os.environ.get('PATH', '')}"}
        broken_tmp = {**env, "TMPDIR": str(tmp_path / "no-such-dir")}
        script = _script()

        def _run(env_map: dict, *, closed_fd: bool) -> subprocess.CompletedProcess:
            argv = ["bash", "-e", "-c",
                    ("exec 2>&-\n" + script) if closed_fd else script]
            kw = {"cwd": str(ROOT), "env": env_map,
                  "stdout": subprocess.PIPE, "text": True, "timeout": 120}
            if closed_fd or not os.path.exists("/dev/full"):
                return subprocess.run(argv, stderr=subprocess.PIPE, **kw)
            with open("/dev/full", "w", encoding="utf-8") as full:
                return subprocess.run(argv, stderr=full, **kw)

        # (a) the loop's own writes and the per-title warning, on a broken stream…
        # (b) and the `mktemp`-failure warning, which only a failing `mktemp` reaches.
        for label, env_map in (("a green reading", env),
                               ("an unusable $TMPDIR", broken_tmp)):
            for shape in ("a stream that cannot accept a write", "a CLOSED fd 2"):
                done = _run(env_map, closed_fd=(shape == "a CLOSED fd 2"))
                assert done.returncode == 0, (
                    f"{shape} REDDENED {label} — the #13192 class arriving through the "
                    f"fix's own warning; every `>&2` write on this path (the `mktemp` arm, the "
                    f"loop's, and the per-title warning) needs its own guard; rc="
                    f"{done.returncode} out={done.stdout!r} err={done.stderr!r}")

    def test_the_substrate_own_warning_stays_an_annotation(self, tmp_path):
        """⛔ The passthrough branch, driven by a REAL `::warning::` from the substrate
        (`af_open_issue`'s forged-title line: the search matched a look-alike that is
        neither ours nor the exact title). A warning on this path must stay an
        ANNOTATION — demoting it to `    [ledger] …` would silence the one loud line
        the substrate emits, and a substring/`splitlines` test cannot see the
        difference: the reviewer's demote-mutant passed every pin before this one."""
        stub = tmp_path / "stub-lookalike"
        stub.mkdir()
        body = ('{"total_count": 1, "incomplete_results": false, "items": '
                '[{"number": 7, "title": "CONSENT_TOKEN_SECRET: a look-alike, not ours",'
                ' "user": {"login": "someone-else"}, "state": "open"}]}')
        gh = stub / "gh"
        gh.write_text("#!/bin/sh\n" f"echo '{body}'\nexit 0\n")
        gh.chmod(0o755)
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode == 0, done.stderr
        # ⛔ THE GREEN-RUN CONTRACT ON THIS ARM TOO: a `::error::` emitted anywhere on the
        # pass-through branch makes the RUN an error while the step exits 0 — the phantom
        # red this PR exists to remove — and the scoped assertions below (which look only
        # at lines containing "matched"/"look-alike") cannot see it. Measured: an
        # `echo "::error::…"` beside the `'::warning::'*)` arm kept all ten pins green.
        assert not _reddening_annotations(done), (
            "the substrate pass-through arm emitted an ERROR annotation on a GREEN "
            f"reading: {_streams(done)!r}")
        passthrough = _passthrough_candidates(_streams(done))
        assert passthrough, (
            f"the substrate's warning never reached the log: {done.stderr!r}")
        assert all(ln.lstrip().lower().startswith("::warning::") for ln in passthrough), (
            f"the substrate's warning was DEMOTED to a plain log line — on this path a "
            f"warning IS a warning: {passthrough}")
        assert not [ln for ln in passthrough if "[ledger]" in ln], (
            f"the warning was re-marked as the error stream: {passthrough}")

    def test_a_broken_log_stream_cannot_abort_the_green_arm(self, tmp_path):
        """The `done < "$errf" || true` guard, on the EXTRACTED function (#14969 review, P2).

        That guard exists so a failing `>&2` write inside the drain loop cannot abort
        `resolve_ledger` under the runner's `-e` — the #13192 class arriving through its
        own fix, on a GREEN reading. MEASURED here: as shipped rc=0, with the guard
        deleted rc=1.

        ⛔ NOT THE ONLY PIN ON IT, AND AN EARLIER VERSION OF THIS DOCSTRING SAID IT WAS
        (round 30, P2 — a false "measured" claim, which is the class this PR exists to
        close). It read "deleting the guard left every pin in this file GREEN", and that
        was true only before `test_a_BROKEN_LOG_STREAM_still_leaves_a_green_reading_green`
        landed: at this head, deleting the guard reds BOTH this test and that neighbour,
        so the neighbour already killed the mutant (measured: 2 failed, 35 passed).
        Nor does a whole-step run "re-open fd 2": `2>"$errf"` binds only the
        `auto-file-issue.sh` CHILD, the shell's own fd 2 stays broken, which is exactly
        why the neighbour's whole-step `/dev/full` arm reaches the loop at all.

        What this test still adds is the narrower harness — the extracted function alone,
        fd 2 closed immediately before the call, no step scaffolding — so a future change
        that breaks only the standalone function is still caught. It does NOT add a
        second discriminating shape; the neighbour is the broader pin.
        """
        script = _script()
        # ⛔ ONE EXTRACTOR (#15022 review cycle 4, P3). This arm carried its own inline
        # brace walk while `_bash_fn_line_span` carried an indentation rule for the SAME
        # function, and on a de-indented-signature hoist they disagreed by 100 lines. It
        # also spelled the signature literally, so a future rename escaped as a bare
        # `ValueError` — the class #14969 exists to close.
        fn = _resolve_ledger_fn_text(script)
        stub, _calls = _stub(tmp_path, 1)             # the ledger cannot be read
        done = subprocess.run(
            ["bash", "-e", "-c",
             f'{fn}\nexec 2>&-\nresolve_ledger "a title" "a why"\n'],
            cwd=str(ROOT), capture_output=True, text=True, timeout=120,
            env={**os.environ, "GH_TOKEN": "stub",
                 "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode == 0, (
            "a BROKEN log stream aborted the green arm — the `done < \"$errf\" || true` "
            f"guard is gone, so a green reading can be reddened by bookkeeping; "
            f"rc={done.returncode}")

    def test_a_HEALTHY_ledger_search_warns_NOTHING(self, tmp_path):
        """The false direction of the same guard: a resolve that SUCCEEDS on a green
        reading must produce NO warning and NO annotation — three `::warning::` every
        30 minutes on a healthy run is the noise the warning exists to avoid, and
        `if true;` in place of the `rc` guard passed every other pin here.

        ⛔ The name says `_NOTHING` because that is the contract; an earlier name
        (`…_warns_at_all`) asserted the OPPOSITE of the body, so a failure summary
        read `…_warns_at_all FAILED` for a pin that grades the ABSENCE."""
        stub, calls = _healthy_stub(tmp_path)
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "0", "VERDICT": "AGREE", "GH_TOKEN": "stub",
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode == 0, done.stderr
        # ⛔ …and the ABSENCE arm folds case too (#14969 review round 26, P1): a
        # case-sensitive negative lets a recased warning escape the healthy-path pin.
        assert not any(ln.lstrip().lower().startswith("::warning::")
                       for ln in _streams(done).splitlines()), (
            f"a HEALTHY ledger resolve warned — the guard is not reading `rc`: {done.stderr!r}")
        # `::notice::` is legal here (that IS the substrate's happy-path output); an
        # `::error::` is not, in either stream.
        assert not _reddening_annotations(done), (
            f"a healthy green run carried an error annotation: {_reddening_annotations(done)}")
        log = unquote(calls.read_text(encoding="utf-8")) if calls.is_file() else ""
        for title in TITLES:
            assert title in log, (
                f"the successful resolve for {title!r} never ran; gh log={log!r}")

    def test_every_dash_an_editor_autoconverts_is_a_clause_boundary(self):
        r"""Every dash a word processor substitutes for `—` ends the denial's reach.

        ⛔ A BYPASS PINNED BY ITS MEASURED SHAPE (#14969 review round 13, P1). The
        boundary set carried `\s*—\s*` alone, so with an en dash, a spaced hyphen, a
        doubled hyphen or an ellipsis the window before `OPEN` ran back into the
        PREVIOUS clause — where `did not confirm` excused it. MEASURED at
        `abc403432e` by rewriting the real AT clause: the four non-em-dash spellings
        kept all 11 pins GREEN, the em-dash one red. Each spelling below is the same
        claim and must be graded as one.

        MUTANT that reverts this pin: drop the `[—–]`/hyphen/ellipsis alternatives from
        `_CLAUSE_BREAK`, and every row except the em dash fails here.
        """
        denial = ("a close whose response did not confirm it leaves the state "
                  "unverified")
        for sep in ("—", "–", "-", "--", "…"):
            text = f"{denial} {sep} the issue may stay open (no later tick writes it)"
            assert "open" in unnegated_state_terms(text), (
                f"a state claim after {sep!r} is excused by a negator in the PREVIOUS "
                f"clause — the boundary set does not treat that dash as a clause "
                f"break: {text!r}")
            # No surrounding spaces: the em/en dash and the ellipsis are boundaries
            # tight too (a spaced-hyphen form is only ordinary WITH spaces).
            if sep in ("—", "–", "…"):
                tight = f"{denial}{sep}the issue may stay open"
                assert "open" in unnegated_state_terms(tight), (
                    f"a tight {sep!r} is not a clause boundary: {tight!r}")
        # …and the trade stays the safe one: a DENIAL after the same dash is still a
        # denial, so the pin cannot be satisfied by refusing every dash-joined clause.
        assert unnegated_state_terms("the issue is not open – it is closed now") == [
            "closed"], (
            "a denial after a dash was mis-graded as a claim — the boundary change "
            "must widen only what ENDS a denial's reach, never what starts one")

    def test_the_normalisation_reaches_what_it_claims_to_close(self):
        r"""Each normalisation `_plain()` performs is graded, not merely described.

        ⛔ A CLAIM IN A COMMENT WITH NOTHING THAT CAN FAIL (#14969 review round 28, P2).
        `_plain()`'s docstring states two rules as MEASURED bypasses it closed — the `_`
        strip (`_` is a word character, so `\b(?:open|…)\b` cannot match `_OPEN_`) and the
        U+2019 fold (`won’t` was not a denial at all). MEASURED: deleting EITHER from that
        one return line left all 37 pins green, so the file graded its dash class with a
        pin and left these two unpinned — a false PASS exactly one level under the case
        this file exists to police for artifacts. And the fold was genuinely not reaching
        `_denies_the_retry`, which matched the raw segment.

        MUTANT that reverts this pin: delete `.replace("_", "")` from `_plain()` (the first
        assertion fails on `_OPEN_`), or delete `.replace("\u2019", "'")` (both apostrophe
        assertions fail). """
        assert unnegated_state_terms("the state is _OPEN_") == ["open"], (
            "`_OPEN_` went ungraded — the `_` strip is not applied, and `_` being a word "
            "character means the state-term pattern cannot see it")
        assert unnegated_state_terms("the state is **OPEN**") == ["open"]
        assert _denies_the_retry(
            "a transient search fault won\u2019t be retried by the next green tick"), (
            "a typographic apostrophe is not a denial — the U+2019 fold does not reach "
            "_denies_the_retry")
        assert _denies_the_retry(
            "a transient search fault isn\u2019t retried by the next green tick")

    def test_a_CR_before_an_error_prefix_is_still_neutralised(self, tmp_path):
        r"""A bare CR must not smuggle a fresh `::` line past the `[ledger]` marker.

        ⛔ LATENT, AND STATED AS SUCH (#14969 review round 13, P2). `read` splits only
        on `\n`, so `\r::error::…` arrives intact, misses both literal arms and falls to
        `*)` — emitting `    [ledger] \r::error::…`. Both the runner's line reader and
        `splitlines` (which the pins use) treat `\r` as a terminator, so the stream then
        carries a FRESH line beginning `::`, which is exactly the annotation the marker
        exists to prevent. Today's substrate emits 0 CR bytes, so this is robustness,
        not the live #13192 shape — but the comment's promise is absolute.

        Driven on the EXTRACTED `resolve_ledger` against a stub substrate writing
        `\r::error::MARK boom`, because the real substrate cannot be made to emit a CR.
        MUTANT: delete `line=${line//$'\r'/}` — this pin then sees `::error::MARK boom`
        as a line of its own and fails.
        """
        script = _script()
        fn = _resolve_ledger_fn_text(script)
        sub = tmp_path / ".github" / "scripts"
        sub.mkdir(parents=True)
        (sub / "auto-file-issue.sh").write_text(
            "#!/bin/sh\nprintf '\\r::error::MARK boom\\n' >&2\nexit 1\n",
            encoding="utf-8")
        done = _bash("set -e\n" + fn + '\nresolve_ledger "title" "why"\n',
                     cwd=tmp_path, env={})
        assert done.returncode == 0, done.stderr
        assert "MARK boom" in _streams(done), (
            f"the substrate's CR-prefixed diagnostic was lost rather than marked "
            f"inert: {_streams(done)!r}")
        assert not _reddening_annotations(done), (
            "a bare CR before `::error::` survived the `[ledger]` marker, so the "
            "diagnostic annotates the GREEN run it was meant to explain: "
            f"{_reddening_annotations(done)!r}")

    def test_a_substrate_line_with_no_trailing_newline_still_reaches_the_log(
            self, tmp_path):
        r"""An unterminated FINAL stderr line must not be silently dropped.

        ⛔ THIS PINS A GUARD THAT WAS ALREADY ARGUED FOR IN PROSE (#14969 review
        round 22, P2). `consent-key-drift.yml` calls `|| [ -n "$line" ]`
        "IS LOAD-BEARING", and states a measurement against
        `first reason\nlast reason with NO trailing newline` — but nothing executable
        graded it, so deleting the guard left every check green. That is the exact
        defect this file's own rule forbids: *a comment that says 'measured' is not a
        pin; the table is the same measurement, executable.*

        Latent today (`af_err` uses `echo`, which terminates its line), which is the
        same class as the CR and `mktemp` pins above — and the diff exists so the
        reason SURVIVES as evidence, so losing the last line to a missing newline is
        the failure this arm is for.

        Driven on the EXTRACTED `resolve_ledger` against a stub substrate writing
        `printf 'first reason\nlast reason'`. MUTANT: reduce the loop head to
        `while IFS= read -r line` — this pin then loses `last reason` and fails.
        """
        script = _script()
        fn = _resolve_ledger_fn_text(script)
        sub = tmp_path / ".github" / "scripts"
        sub.mkdir(parents=True)
        (sub / "auto-file-issue.sh").write_text(
            "#!/bin/sh\nprintf 'first reason\\nlast reason' >&2\nexit 1\n",
            encoding="utf-8")
        done = _bash("set -e\n" + fn + '\nresolve_ledger "title" "why"\n',
                     cwd=tmp_path, env={})
        assert done.returncode == 0, done.stderr
        streams = _streams(done)
        for reason in ("first reason", "last reason"):
            assert reason in streams, (
                f"the substrate diagnostic {reason!r} is in NEITHER stream — a bare "
                f"`while read` DROPS a final line that carries no trailing newline, "
                f"so the only reason the ledger failed was lost: {streams!r}")

    def test_a_legacy_bracket_error_prefix_is_neutralised(self, tmp_path):
        """The runner's LEGACY parser finds `##[` anywhere, so the marker is not enough.

        ⛔ THE `[ledger]` MARKER DEFEATS ONE OF TWO SYNTAXES (#14969 review round 22,
        P2). `ActionCommand.TryParseV2` requires the `::` prefix after trimming, but
        when it declines the runner falls back to `ActionCommand.TryParse`, which does
        `int prefixIndex = message.IndexOf(Prefix);` with `Prefix = "##["` — i.e. the
        prefix is accepted MID-LINE. A captured stderr line carrying `##[error]`
        therefore annotates the green run regardless of the marker. Verified against
        `src/Runner.Common/ActionCommand.cs`.

        Driven on the EXTRACTED `resolve_ledger` against a stub substrate writing the
        three spellings the runner's legacy parser ACCEPTS: the plain form, the
        CASE-VARIED form (registration is `OrdinalIgnoreCase`), and the
        PROPERTY-BEARING form (`##[error file=x;line=3]`).

        ⛔ ALL THREE ARE LOAD-BEARING (#14969 review round 23, P2). Pinning only
        `##[error]` let a NARROWING of the substitution — `${line//'##['/'# #['}`
        reduced to `${line//"##[error]"/…}` — keep all 15 pins green while
        `##[ERROR]boom` still annotated a green run. The pin must feed every spelling
        the parser accepts, or it protects only the mutants its author imagined.
        MUTANT: delete `line=${line//'##['/'# #['}` — `_reddening_annotations` (which
        now grades the GRAMMAR, case-insensitively) sees the surviving legacy command
        and fails.
        """
        script = _script()
        fn = _resolve_ledger_fn_text(script)
        sub = tmp_path / ".github" / "scripts"
        sub.mkdir(parents=True)
        (sub / "auto-file-issue.sh").write_text(
            "#!/bin/sh\n"
            "printf '##[error]MARK legacy boom\\n"
            "##[ERROR]MARK case boom\\n"
            "##[error file=x;line=3]MARK prop boom\\n"
            # ⛔ THE V2 PROPERTY FORM IS ITS OWN SHAPE (#14969 review round 25, P2).
            # `::error file=x;line=3::boom` does NOT match the `'::error::'` arm (the
            # command name is followed by a space, not `::`), so it falls to `*)` — and
            # there the `[ledger]` marker is the ONLY thing standing between it and a
            # green run annotated red. Measured: dropping the marker from the `*)` arm
            # kept every pin green, because no fixture fed a captured line in this form.
            "::error file=x;line=3::MARK v2prop boom\\n' >&2\n"
            "exit 1\n",
            encoding="utf-8")
        done = _bash("set -e\n" + fn + '\nresolve_ledger "title" "why"\n',
                     cwd=tmp_path, env={})
        assert done.returncode == 0, done.stderr
        for mark in ("legacy boom", "case boom", "prop boom", "v2prop boom"):
            assert mark in _streams(done), (
                f"the substrate's legacy-prefixed diagnostic {mark!r} was dropped "
                f"rather than marked inert: {_streams(done)!r}")
        assert not _reddening_annotations(done), (
            "a legacy `##[…]` command survived to annotate the GREEN run it was meant "
            "to explain — the marker only defeats the `::` syntax, and the runner's "
            "second parser matches `##[` + a REGISTERED COMMAND NAME at ANY offset, "
            "case-insensitively and with properties allowed: "
            f"{_reddening_annotations(done)!r}")


class TestTheAnnotationDetectorModelsTheRunnersGrammar:
    """⛔ THE DETECTOR IS THE PROTECTION, SO THE DETECTOR IS WHAT IS PINNED.

    (#14969 review round 24, P2.) Measured: reverting `_reddening_annotations` to the
    old `"##[error]" in ln` substring left ALL 15 pins green, and dropping `re.I` from
    it reds nothing either — because the workflow's own `##[` neutralisation makes the
    emitted stream inert whatever the detector says. So the detector was carrying the
    protection while nothing graded it: one "this regex is overkill" refactor and it
    vanishes silently. These pins call it DIRECTLY, on synthetic streams, so the
    grammar it models is graded on its own.

    Both directions are pinned, because both are real: a MISS is a green run annotated
    red (the #13192 defect), and an OVER-RED is a pin failing on a CORRECT fix, which
    this file calls out three times as the unacceptable direction. Every shape below was
    checked against `ActionCommand.TryParse` (`src/Runner.Common/ActionCommand.cs:132-156`)
    and `ActionCommandManager` (`src/Runner.Worker/ActionCommandManager.cs:25`, `:44`).
    """

    @staticmethod
    def _flagged(line: str) -> bool:
        return bool(_reddening_annotations(
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=line)))

    @pytest.mark.parametrize("line", [
        "##[error]boom",                  # the plain form
        "##[ERROR]boom",                  # OrdinalIgnoreCase registration
        "##[error file=x;line=3]boom",    # name up to the first space -> properties
        "text before ##[error]boom",      # TryParse: IndexOf(Prefix), ANY offset
        "::error::boom",                  # the V2 form
        "::ERROR::boom",                  # V2 command name is OrdinalIgnoreCase
        "::error file=x::boom",           # V2 with properties
        "::resume-commands:: ##[error] boom",   # NOT a V2 command -> legacy runs (round 25)
        "::bogus-not-registered:: ##[error] boom",
    ])
    def test_the_runner_accepts_this_and_a_green_run_would_be_annotated(self, line):
        assert self._flagged(line), (
            f"{line!r} is accepted by the runner as an ERROR command, so it would "
            f"annotate a GREEN run — the detector MISSED it, which is the #13192 "
            f"defect itself")

    @pytest.mark.parametrize("line", [
        "##[ error]boom",          # name is `" error"`, spaceIndex==0 -> name `""`
        "##[\terror]boom",         # a tab is not the name/property separator
        "##[error boom",           # no `]` -> rbIndex < 0 -> TryParse false
        "##[error,file=x]boom",    # no space -> name is `error,file=x`; legacy uses `;`
        "##[erroring]boom",        # name would be `erroring` -> unregistered
        "##[errors]boom",          # likewise
        "::notice::see ##[error] usage",   # V2 parses as ONE notice; legacy never runs
        "::warning::##[error] usage",      # same, as a warning
        "##[bogus] then ##[error] x",      # TryParse takes ONLY the FIRST `##[` (no rescan)
        "plain text, no command at all",
    ])
    def test_the_runner_rejects_this_so_flagging_it_would_red_a_correct_fix(self, line):
        assert not self._flagged(line), (
            f"{line!r} is NOT an error command the runner would act on, so flagging "
            f"it fails a pin on a CORRECT fix — the false-red direction this file "
            f"names as the unacceptable one: {_reddening_annotations(subprocess.CompletedProcess(args=[], returncode=0, stdout='', stderr=line))!r}")

    def test_the_detector_is_case_insensitive_and_not_a_substring_match(self):
        """The two properties that are deliberately load-bearing, stated as one pin.

        MUTANT: `m.group(1).lower()` -> `m.group(1)` at `_legacy_error_at_first_prefix`
        -> `##[ERROR]boom` reds (the fold is a `.lower()` CALL, NOT the `re.I` flag —
        MEASURED at review round 26: flipping `re.I` to `re.ASCII` on `_LEGACY_PREFIX_RE`
        leaves every pin GREEN, because the pattern holds no case-bearing literal).
        MUTANT: drop the `.lower()` in `_v2_command_name` -> `::ERROR::boom` reds (that
        row exists for exactly this: before round 26 there was no `::ERROR::` accept row,
        so the V2 fold was ungraded too).
        MUTANT: revert to `"##[error]" in ln` -> `##[ERROR]boom` and
        `##[error file=x;line=3]boom` red.
        """
        assert self._flagged("##[ERROR]boom") is True
        assert self._flagged("##[erroring]boom") is False


class TestARedReadingStillFailsLoudly:
    def test_a_red_reading_with_an_unreadable_ledger_is_still_red(self, tmp_path):
        """⛔ The fix lives on the GREEN arm only. On a red reading the failing run
        IS the alert, so a `file` that cannot search must fail the step — a
        warning there would be the monitor going deaf (#2140)."""
        stub, _calls = _stub(tmp_path, 1)
        done = _bash(_script(), cwd=ROOT, env={
            "RC": "1", "VERDICT": "MISMATCH", "GH_TOKEN": "stub",
            "GITHUB_SERVER_URL": "https://example", "GITHUB_REPOSITORY": "o/r",
            "GITHUB_RUN_ID": "1",
            "PATH": f"{stub}:{os.environ.get('PATH', '')}"})
        assert done.returncode != 0, (
            "a RED drift reading was swallowed — the monitor failed open: "
            f"rc={done.returncode} out={done.stdout} err={done.stderr}")

    def test_no_ledger_resolve_is_reachable_from_a_red_reading(self):
        """⛔ THIS CLASS'S DOCSTRING CLAIMS THE FIX IS GREEN-ARM-ONLY; this is the pin.

        The arm above asserts `returncode != 0` and nothing asserted that the RED path
        performs no ledger bookkeeping at all. MEASURED (#14969 review, P2): inserting
        `resolve_ledger "$drift_title" "closing on a red reading"` between the green
        arm's closing `fi` and `body="$(mktemp)"` left the arm above GREEN — and the
        substrate spelling of the same edit (`bash .github/scripts/auto-file-issue.sh
        resolve … || true`) CLOSES the standing ledger issue while a MISMATCH is live,
        which is the monitor claiming a drift is resolved on the reading that says it is
        not. `|| true` also hides the failure, so the `returncode != 0` arm cannot see it:
        the harm is in the DIRECTION that arm cannot measure.

        ⛔ STRUCTURAL, NOT PROSE: this grades where the resolve ENTRY POINTS live in the
        step's own source, not how any sentence reads. Every `resolve_ledger` call and
        every `auto-file-issue.sh resolve` invocation must sit INSIDE the
        `if [ "${RC:-}" = "0" ]` block that gates the green arm, so any resolve added
        outside that guard reds here — in any spelling of the LITERAL script path,
        INCLUDING the `\\`-continuation
        ⛔ NOT "AT ANY POSITION IN THE FILE" (#15023 review round 27, P2/B — MEASURED). An
        earlier cut of this sentence read as an unconditional closure, and it was one: until
        round 27 an argument `if` inflated the derived depth and two here-document `fi` bodies
        pushed the arm's END five lines past its real one, so a literal-path substrate
        `resolve` below the guard was classified INSIDE and this pin returned GREEN on it
        (suite `154 passed`). What this rule guarantees is the SPELLING of the call, not its
        position under every artifact — the depth derivation is the thing that decides
        position, and `_if_opens` + `_fi_closes` are what make it hold. Stated here because a
        closure claim that outruns the rule is the class this file refuses everywhere else.
        wrapping this file uses for every long substrate call. The block's extent is read
        from `if`/`fi` DEPTH, which is what makes it robust to the guard line, the `fi` line,
        the body or the whole arm being re-indented. The helper's own DEFINITION is excluded
        from the count: a
        shell function resolves nothing until it is CALLED, so hoisting the inert
        `resolve_ledger() { … }` above the guard is behaviourally identical and stays green
        (#14969 review, P2 — the first cut excluded only the signature line and false-blocked
        that artifact).

        ⛔ AND THE DERIVATION ITSELF IS GRADED — a claim in a comment with nothing that can
        fail was this file's round-28 P2 one level up, and round 29 (#15022) found the same
        class here: both tolerances named above describe shapes the CHECKED-IN step does not
        have, so a revert of either left every pin that existed at the time green
        (MEASURED, 39 tests then). The scan is lifted into
        `_ledger_resolve_scan` and pinned on crafted copies of the real step by
        `test_the_red_arm_scan_is_graded_on_crafted_inputs`.

        """

        script = _script()
        start, end = _green_arm_line_span(script.splitlines())
        inside, outside = _ledger_resolve_scan(script)
        assert inside, (
            "NO ledger-resolve entry point sits inside the green arm — the pin would "
            "then pass on a script that resolves the ledger nowhere at all, which is a "
            "different change from the one it grades (#14969 review, non-vacuity)")
        assert not outside, (
            "a ledger resolve is reachable from a RED reading: "
            + ", ".join(f"line {i + 1}: {text.strip()!r}" for i, text in outside)
            + f". The green arm is the `{_GREEN_ARM_GUARD}` block at line {start + 1}.."
            f"{end + 1}; bookkeeping OUTSIDE it runs while a MISMATCH is live, so the "
            "monitor would close the ledger issue on the very reading that says the drift "
            "is real (#2140, #13192). The fix lives on the GREEN arm only")

    def test_the_red_arm_scan_is_graded_on_crafted_inputs(self):
        r"""Both tolerances the red-arm pin ships are graded by a MUTANT, not described.

        ⛔ A CLAIM IN A COMMENT WITH NOTHING THAT CAN FAIL (#15022 review round 29, P2 —
        MEASURED). `test_no_ledger_resolve_is_reachable_from_a_red_reading` tolerates two
        shapes the checked-in step does NOT have: (1) the inert `resolve_ledger() { … }`
        definition HOISTED above the green arm's guard, (2) the definition re-indented as a
        whole, (3) a LIVE `resolve_ledger` written after the definition's closing brace,
        (4) an inner brace group OR a de-indented signature in the definition itself, and
        (5) the green ARM re-indented / a wrapped resolve outside it. Because none of those
        shapes exists in the real workflow, reverting any tolerance was INVISIBLE —
        measured: restoring the signature-only filter (`not norm.startswith("resolve_ledger()")`)
        gave a fully green suite (39 pins then); restoring the whole-close-line exclusion
        for (3) reported GREEN on
        an artifact origin/main reports RED; reverting the brace walk to the indentation rule
        for (4) gave `40 passed`; and reverting either the arm span or the continuation join
        for (5) also gave `40 passed`. Every one of those reversions silently restores a
        false BLOCK or a false PASS, which is the direction this file names as unacceptable.

        So the derivation is graded HERE, on crafted copies of the real step — the same
        remedy `test_the_normalisation_reaches_what_it_claims_to_close` applies to
        `_plain()`.

        ⛔ NOT EVERY ROW IS A DISCRIMINATION ROW, AND SAYING WHICH IS IS PART OF THE GRADE
        (#15022 review cycle 13, P3 — MEASURED). This docstring used to say "each crafted
        input reds the PRE-FIX derivation and greens the shipped one". Several rows evaluate
        no pre-fix expression at all and grade a DIFFERENT property instead — that the
        shipped derivation SEES the hazard (non-vacuity, so the pin cannot pass on a step
        that resolves the ledger nowhere) or that a semantics-free edit does not move a
        derived span. A legacy evaluation would not strengthen those, and claiming one is a
        claim with nothing behind it — the class this file's round-28/29 P2s name. The
        per-row notes mark which is which; only the rows carrying an explicitly evaluated
        legacy expression (or a `does not fool the PRE-FIX …` guard) demonstrate
        discrimination.
        """
        script = _script()
        lines = script.splitlines()
        def_first, def_last = _bash_fn_line_span(lines, "resolve_ledger")
        guard_start, guard_end = _green_arm_line_span(lines)

        # ---- (a) HOIST the inert definition above the guard ---------------------------
        # Idiomatic bash, and what happens the moment a second green reading is added.
        # The function resolves nothing until it is CALLED, so this must stay GREEN.
        #
        # ⛔ THE INPUT MUST NOT ASSUME WHERE THE CHECKED-IN STEP HAS THE DEFINITION
        # (#15022 review cycle 5, P1 — MEASURED). An earlier cut asserted the crafted text
        # DIFFERED from the checked-in step, so a workflow that ALREADY carries the hoisted
        # shape made that assertion fire (`1 failed`, "the hoist produced the original
        # step") — the false BLOCK this row exists to TOLERATE, re-introduced one level up,
        # on the exact edit the PR body names as imminent. The row grades the PROPERTY, so
        # it moves the definition only when there is something to move and grades the
        # checked-in step when there is not.
        if guard_start < def_first < guard_end:
            hoisted_lines = lines[:def_first] + lines[def_last + 1:]
            guard_at = [i for i, ln in enumerate(hoisted_lines)
                        if _is_green_arm_guard(ln)]
            assert len(guard_at) == 1, (
                "the crafted hoist could not locate the green arm's guard — the input "
                "this row grades is not the shape it claims, so a pass would be vacuous")
            hoisted = "\n".join(
                hoisted_lines[:guard_at[0]]
                + lines[def_first:def_last + 1]
                + hoisted_lines[guard_at[0]:]) + "\n"
        else:
            # already outside the green arm — grade the checked-in step as it stands
            hoisted = script
        h_guard_start, h_guard_end = _green_arm_line_span(hoisted.splitlines())
        h_def_first, _h_def_last = _bash_fn_line_span(
            hoisted.splitlines(), "resolve_ledger")
        assert not h_guard_start < h_def_first < h_guard_end, (
            "the crafted hoist left the definition INSIDE the green arm — the input does "
            "not reproduce the shape this row grades")

        inside, outside = _ledger_resolve_scan(hoisted)
        assert inside, (
            "the hoisted definition swallowed the GREEN arm's own entry points — the "
            f"definition span is over-wide: inside={inside!r}")
        assert outside == [], (
            "a HOISTED inert definition reds the pin: its body call is not a resolve "
            "entry point (a shell function resolves nothing until it is called), so "
            f"counting it is the false BLOCK #15022 closes. Got: {outside!r}")

        # …and this input genuinely DISCRIMINATES: the pre-fix signature-only filter reds it.
        legacy_outside = [
            (i, norm)
            for i, norm in (
                (i, " ".join(t.split()))
                for i, t in _step_logical_lines(hoisted.splitlines()))
            if ("auto-file-issue.sh resolve" in norm
                or ("resolve_ledger" in norm
                    and not norm.startswith("resolve_ledger()")))
            if not h_guard_start < i < h_guard_end]
        assert legacy_outside, (
            "the hoisted input does not red the PRE-FIX filter either — it grades "
            "nothing, so this row is vacuous")

        # ---- (b) a resolve APPENDED outside the green arm ----------------------------
        # The hazard the pin exists for; both derivations must red it. This is the
        # non-vacuity leg of (a).
        _, b_outside = _ledger_resolve_scan(
            script + '\nresolve_ledger "crafted" "outside the guard"\n')
        assert b_outside, (
            "a resolve appended outside the green arm went ungraded — the scan is no "
            "longer the hazard detector this test relies on")

        # ---- (c) the definition re-indented -------------------------------------------
        # Semantics-free; the false BLOCK #15022 (b) closes. The span must still be the
        # definition's OWN lines.
        #
        # ⛔ RE-INDENT THE DEFINITION ITSELF, NOT "THE ARM" (#15022 review cycle 5, P1 —
        # MEASURED). An earlier cut re-indented the guard…fi range and asserted the closing
        # brace landed at exactly 4 spaces — true only while the definition sits INSIDE the
        # arm at parsed indent 2. A hoisted definition is not re-indented by that edit
        # (`2 != 4`) and an arm re-indented in the WORKFLOW produced `6 != 4`: two false
        # BLOCKs, on semantics-free edits, from hard-coding the checked-in step's shape.
        # Moving the definition's own lines grades the property wherever it sits.
        orig_close_indent = len(lines[def_last]) - len(lines[def_last].lstrip())
        # +2 is the shape the PR names; if the checked-in brace itself sits at indent 0 a
        # +2 shift would land it exactly on the pre-fix spelling's two spaces, so shift +4
        # there and keep the row discriminating instead of vacuous.
        delta = 2 if orig_close_indent != 0 else 4
        reindented_lines = list(lines)
        for i in range(def_first, def_last + 1):
            if reindented_lines[i].strip():
                reindented_lines[i] = " " * delta + reindented_lines[i]
        reindented = "\n".join(reindented_lines) + "\n"

        fn = _resolve_ledger_fn_text(reindented)
        span_end = reindented.index(fn) + len(fn)
        # ⛔ THE PROPERTY, NOT THE SPELLING (#15022 review cycle 13, P1 — MEASURED). A literal
        # `startswith("resolve_ledger() {")` red a semantics-free respelling here even after
        # the span walker learned all four forms, so this row re-introduced the false BLOCK
        # one level up.
        assert _fn_opener("resolve_ledger").match(fn.lstrip().splitlines()[0].strip()), (
            f"the re-indent moved the derived span off the definition: {fn[:60]!r}")
        closing = fn.rstrip("\n").splitlines()[-1]
        assert closing.strip().startswith("}"), (
            f"the re-indented span does not end on the closing brace: {closing!r}")
        closing_indent = len(closing) - len(closing.lstrip())
        assert closing_indent == orig_close_indent + delta, (
            "the crafted re-indent did not reach the definition's own closing brace "
            f"({closing_indent} != {orig_close_indent + delta}) — this input does not "
            "reproduce the shape #15022 (b) closes, so it grades nothing")
        assert closing_indent != 2, (
            "the crafted re-indent left the closing brace at the two spaces the pre-fix "
            "spelling hard-codes, so this row grades nothing")

        # …and the PRE-FIX spelling cannot land on that span: it is anchored on a literal
        # `name() {` and closed by a `}` at exactly TWO spaces. Both halves are EVALUATED in
        # this row — first on the PRISTINE step, so the row shows the pre-fix derivation is
        # faithful there (not a strawman), then on the crafted one, where it produces no
        # span at all.
        # ⛔ "IT LANDS ELSEWHERE" WAS SATISFIED BY "IT LANDS NOWHERE" (#15022 review cycle
        # 17, P3 — MEASURED). The previous cut allowed `legacy_end == -1`, and that is
        # exactly what this input produced (`legacy_end == -1`, `span_end == 14328`), so the
        # leg demonstrated nothing a derivation which finds NOTHING would not also satisfy.
        # ⛔ THE PRE-FIX DERIVATION IS ITSELF SPELLING-BOUND (#15022 review cycle 13, P1 —
        # MEASURED). It anchors on the literal `name() {`, so on a workflow spelled
        # `function name {` it raises `ValueError` instead of landing elsewhere. The `how`
        # return records WHICH half missed, so a row that stops grading says why.
        def _legacy_two_space_span(text: str):
            """(derived TEXT, how) for the PRE-FIX rule, re-derived as INDENT arithmetic.

            The origin cut was `text.index("\\n  }\\n", start)` — a literal
            newline-plus-two-spaces-plus-brace needle hard-coded into a test arm. Row (f)
            reds exactly that shape, and it is right to: a span restated as a needle is how
            #15022 (b)'s false BLOCK came back three times. The RULE is "the first `}` line
            at exactly the definition's hard-coded indent", so it is spelled that way —
            same evaluated semantics, nothing for a needle detector to catch.
            """
            _ls = text.splitlines(keepends=True)
            _off, _acc = [], 0
            for _ln in _ls:
                _off.append(_acc)
                _acc += len(_ln)
            # ⛔ THE ANCHOR IS SPELLING-AGNOSTIC, LIKE THE SHIPPED READER (#15023 review
            # round 15, P2 — MEASURED). A literal `"resolve_ledger() {"` search made this
            # PRECONDITION red the suite on every semantics-free respelling — `resolve_ledger
            # () {`, `resolve_ledger(){`, `function resolve_ledger {` — while `_fn_opener`
            # two columns up documents those exact spellings as the false BLOCK this file
            # closes. The row's own doctrine is "a false BLOCK on a semantics-free edit is
            # unacceptable one level up", so the legacy emulation is located the same way
            # the shipped one is and only its CLOSE rule stays pre-fix.
            _i = next((k for k, _ln in enumerate(_ls)
                       if _fn_opener("resolve_ledger").search(_ln)), None)
            if _i is None:
                return None, "anchor"           # a respelled definition is not found at all
            _j = next((k for k in range(_i + 1, len(_ls))
                       if _ls[k].lstrip().startswith("}")
                       and len(_ls[k]) - len(_ls[k].lstrip()) == 2), None)
            if _j is None:
                return None, "close"            # no `}` left at the two spaces it hard-codes
            # ⛔ THE SPAN ENDS ON THE BRACE, NOT ON THE LINE (#15023 review round 15, P2 —
            # MEASURED). Returning the whole close LINE swallowed a trailing comment
            # (`}  # end resolve_ledger`), which `_bash_fn_char_span` does not include — so
            # the faithfulness precondition below failed on an INERT comment while the
            # scan-level assertion in the same method passed. Both halves must be compared
            # at the same edge.
            _end_col = _ls[_j].index("}") + 1
            return text[_off[_i]:_off[_j] + _end_col], "span"

        _pristine_fn = _resolve_ledger_fn_text(script)
        _pristine_legacy, _pristine_how = _legacy_two_space_span(script)
        # The legacy anchor starts AT `resolve_ledger`, not at the definition's indent, and
        # its close swallows the line's newline — so the two derivations agree on the
        # definition's TEXT, which is the property this leg needs on the pristine step.
        assert (_pristine_legacy is not None
                and _pristine_legacy.strip() == _pristine_fn.strip()), (
            "the PRE-FIX two-space derivation does not reproduce the definition on the "
            f"PRISTINE step ({_pristine_how}) — this row cannot claim the crafted input "
            "defeats it, because it does not describe the artifact it was faithful to.")
        legacy_derived, legacy_how = _legacy_two_space_span(reindented)
        assert legacy_derived is None, (
            "the pre-fix two-space derivation still produces a span on this crafted input "
            f"({legacy_how}) — the re-indent does not defeat it, so this row grades "
            f"nothing: legacy={legacy_derived!r}, span_end={span_end}")
        assert legacy_how in ("anchor", "close"), (
            f"the pre-fix derivation failed for an unstated reason ({legacy_how!r})")

        # ---- (d) the unreadable shape fails LOUDLY -----------------------------------
        # Names the helper rather than escaping as a bare StopIteration (#15022 P3). The
        # loud failure lives in the EXTRACTOR: `_ledger_resolve_scan` no longer requires
        # `resolve_ledger` to exist (it excludes EVERY definition's span), so the arms that
        # need the definition are what must name the shape they cannot read.
        without_def = "\n".join(lines[:def_first] + lines[def_last + 1:]) + "\n"
        with pytest.raises(AssertionError, match="defines no"):
            _resolve_ledger_fn_text(without_def)

        # ---- (e) the definition's close LINE is only mostly inside the definition -----
        # The definition ends AT its `}`, not at the end of that line. Excluding the whole
        # close line hides a resolve written after the brace — MEASURED: GREEN for this
        # scan where origin/main reported RED, in the pin whose docstring claims "in ANY
        # spelling". The inert spelling (a trailing comment) must stay GREEN, or the false
        # BLOCK this closes comes back one spelling over.
        close_lines = hoisted.splitlines()
        c_first, c_last = _bash_fn_line_span(close_lines, "resolve_ledger")
        c_text = "\n".join(close_lines)
        # Locate the closing brace by CHARACTER, never by "the line ends with `}`": a
        # trailing comment on it is legal bash and this row must not assume its absence or
        # it false-fails the very artifact it exists to protect.
        _cs, c_end = _bash_fn_char_span(c_text, "resolve_ledger")
        assert c_text[c_end - 1] == "}", (
            f"the derived span does not end on a closing brace: {c_text[c_end - 3:c_end + 3]!r}")
        line_at = c_text.rfind("\n", 0, c_end - 1) + 1
        line_end = c_text.find("\n", c_end - 1)
        line_end = len(c_text) if line_end == -1 else line_end
        brace_text = c_text[line_at:c_end]            # the indented `}`, tail excluded

        close_live = (c_text[:line_at] + brace_text
                      + ' ; resolve_ledger "crafted" "on the close line"'
                      + c_text[line_end:])
        assert close_live != hoisted, "the crafted close-line tail produced the original step"
        _, e_outside = _ledger_resolve_scan(close_live)
        assert any("on the close line" in t for _, t in e_outside), (
            "a LIVE resolve written after the definition's closing brace is swallowed by "
            "the close-line exclusion — the pin then reports GREEN on an artifact "
            f"origin/main reports RED (#15022 review cycle 4, P2). Got: {e_outside!r}")

        # …and this input genuinely DISCRIMINATES: the PRE-FIX whole-line exclusion drops it.
        legacy_close_kept = [
            (i, norm)
            for i, norm in ((i, " ".join(t.split()))
                            for i, t in _step_logical_lines(close_live.splitlines()))
            if "resolve_ledger" in norm and not c_first <= i <= c_last]
        assert not any("on the close line" in t for _, t in legacy_close_kept), (
            "the whole-close-line exclusion does not drop this input either — the row "
            "does not discriminate the derivations, so it grades nothing")

        # …while the inert spelling stays green: a trailing COMMENT on that brace is legal
        # bash and semantics-free.
        close_comment = (c_text[:line_at] + brace_text
                         + " # end resolve_ledger" + c_text[line_end:])
        assert close_comment != hoisted, "the crafted comment produced the original step"
        _, e_comment_outside = _ledger_resolve_scan(close_comment)
        assert e_comment_outside == [], (
            "a trailing COMMENT on the closing brace reds the pin — the false BLOCK "
            f"#15022 closes, back in a new spelling. Got: {e_comment_outside!r}")

        # …but a comment ENDING IN A BACKSLASH does not continue the line: bash stops the
        # comment at the PHYSICAL newline, so a resolve on the next line is LIVE. Calling
        # the close line inert here dropped the joined line and reported GREEN on a red-arm
        # resolve — the fail-open direction, and the one `origin/main` still catches
        # (#15022 review cycle 6, P1 — MEASURED).
        close_comment_cont = (c_text[:line_at] + brace_text + " # note " + chr(92)
                              + "\nresolve_ledger \"crafted\" \"after a continued comment\""
                              + c_text[line_end:])
        assert close_comment_cont != hoisted, (
            "the crafted continued-comment tail produced the original step")
        _, ec_outside = _ledger_resolve_scan(close_comment_cont)
        assert any("after a continued comment" in t for _, t in ec_outside), (
            "a resolve after a COMMENT that ends in a backslash is swallowed — bash runs "
            "that line (the comment stops at the physical newline), so the pin reports "
            f"GREEN on a live red-arm resolve. Got: {ec_outside!r}")

        # ---- (g) THE BRACE WALK ITSELF, which replaced an indentation rule whose failure
        # was MEASURED in both directions (#15022 review cycle 5, P2). On the checked-in
        # step the two rules agree EXACTLY, so these rows are the only place the walk is
        # graded on inputs where a politely-failing indent rule would PASS. (Row (d) also
        # happens to catch the revert, but only because the naive rule raises
        # `StopIteration` on a missing definition — an accident of that input, not a grade
        # of either failure DIRECTION.)
        #
        # ⛔ RETURNS None WHEN UNREADABLE, NEVER A BARE `StopIteration` (#15022 review
        # cycle 6, P2 — MEASURED). A whole-step `+2` re-indent puts the de-indented
        # signature at column 0 with no `}` at column 0, so a bare `next()` escaped as
        # `StopIteration` and reddened a semantics-free edit — the exact defect
        # `_green_arm_line_span` was fixed for, re-created here.
        def _indent_rule_line_span(ls: list[str]):
            """The PRE-FIX indentation rule, evaluated in-row so each input PROVES it
            discriminates rather than asserting that it does. None = unreadable."""
            head = next((i for i, ln in enumerate(ls)
                         if _fn_opener("resolve_ledger").match(ln.strip())), None)
            if head is None:
                return None
            ind = len(ls[head]) - len(ls[head].lstrip())
            tail = next((j for j in range(head + 1, len(ls))
                         if ls[j].lstrip().startswith("}")
                         and len(ls[j]) - len(ls[j].lstrip()) == ind), None)
            return None if tail is None else (head, tail)

        width = def_last - def_first + 1

        def _walk_covers(text: str, ls: list[str], want_lines: int) -> tuple[int, int]:
            _s, e = _bash_fn_char_span(text, "resolve_ledger")
            assert text[e - 1] == "}", (
                f"the brace walk did not land on the closing brace: {text[e - 2:e + 12]!r}")
            got = _bash_fn_line_span(ls, "resolve_ledger")
            assert got[1] - got[0] + 1 == want_lines, (
                f"the brace walk covered {got[1] - got[0] + 1} lines, not the whole "
                f"{want_lines}-line definition — the span is no longer bracket-derived")
            return got

        # (g1) TOO SHORT — an inner `{ … } >file` group at the definition's own indent.
        # Measured pre-fix on THIS input: the derived span covers 4 lines of the whole
        # definition, so the extracted text is a `bash` syntax error in the extraction arms.
        g1_lines = list(lines)
        g1_ind = len(g1_lines[def_first]) - len(g1_lines[def_first].lstrip())
        g1_lines[def_first + 1:def_first + 1] = [
            " " * g1_ind + "{",
            " " * (g1_ind + 2) + "echo tick",
            " " * g1_ind + "} >/dev/null",
        ]
        g1_text = "\n".join(g1_lines) + "\n"
        _walk_covers(g1_text, g1_lines, width + 3)
        g1_legacy = _indent_rule_line_span(g1_lines)
        assert g1_legacy is not None and g1_legacy[1] < _bash_fn_line_span(
            g1_lines, "resolve_ledger")[1], (
            "the crafted inner brace group does not fool the PRE-FIX indent rule — this "
            f"row grades nothing, so it cannot protect the walk. Got: {g1_legacy!r}")

        # (g2) TOO LONG — move the definition to the step's TOP, then de-indent ONLY the
        # signature, DOWN TO THE INDENT OF THE FIRST `}` THAT FOLLOWS the definition (the
        # block close the PRE-FIX rule would land on). Deriving that indent from the text
        # keeps the leg discriminating under any uniform re-indent of the step.
        # Measured pre-fix on the pristine step: a 207-line span ending on `} > "$body"`,
        # after which the pin reddened with "NO ledger-resolve entry point sits inside the
        # green arm" — FALSE about that artifact.
        # ⛔ ALWAYS CONSTRUCTIBLE (#15022 review cycle 7, P3 — MEASURED). The previous cut
        # guarded on `out_ind < sig_ind` and was SILENTLY false on a hoisted, fully
        # dedented definition (sig_ind == out_ind == 0), so the walk's TOO-LONG direction
        # went ungraded with no signal. The definition's block is re-indented by +2 first,
        # which makes the signature strictly deeper than `out_ind` on EVERY artifact.
        sig_ind = len(lines[def_first]) - len(lines[def_first].lstrip())
        out_ind = next((len(lines[j]) - len(lines[j].lstrip())
                        for j in range(def_last + 1, len(lines))
                        if lines[j].lstrip().startswith("}")), None)
        if out_ind is None:
            out_ind = 0
        g2_body = [("  " + ln if ln.strip() else ln)
                   for ln in lines[def_first:def_last + 1]]
        g2_body[0] = " " * out_ind + g2_body[0].lstrip()
        g2_rest = lines[:def_first] + lines[def_last + 1:]
        g2_text = "\n".join(g2_body + g2_rest) + "\n"
        assert g2_text != script, (
            f"crafted (g2) produced the original step — the leg cannot be constructed "
            f"(sig_ind={sig_ind}, out_ind={out_ind})")
        g2_lines = g2_text.splitlines()
        _walk_covers(g2_text, g2_lines, width)
        g2_legacy = _indent_rule_line_span(g2_lines)
        assert g2_legacy is not None and g2_legacy[1] > _bash_fn_line_span(
            g2_lines, "resolve_ledger")[1], (
            "the crafted de-indented-signature hoist does not fool the PRE-FIX indent "
            f"rule — this row grades nothing. Got: {g2_legacy!r}")

        # ---- (h) the two OTHER scan tolerances, graded (#15022 review cycle 5, P3) -----
        # The docstring of this test used to claim both were graded while NEITHER was
        # (measured: both reverts left `40 passed`).
        # (h1) the green ARM re-indented +2. A hard-coded `"  fi"` cannot find a `fi` that
        # is now at four spaces. Grading the SPLIT alone is not enough — MEASURED: the
        # hard-coded rule lands on some LATER two-space `fi`, yields a wrong span, and the
        # split coincides, so `40 passed`. The SPAN itself is what must be pinned.
        arm_lines = list(lines)
        for i in range(guard_start, guard_end + 1):
            if arm_lines[i].strip():
                arm_lines[i] = "  " + arm_lines[i]
        arm_reindented = "\n".join(arm_lines) + "\n"
        assert arm_reindented != script, "the arm re-indent produced the original step"
        assert _green_arm_line_span(arm_lines) == (guard_start, guard_end), (
            "the +2 arm re-indent moved the green arm's derived span — "
            "`_green_arm_line_span` is not indentation-independent: "
            f"{_green_arm_line_span(arm_lines)} != {(guard_start, guard_end)}")
        h1_inside, h1_outside = _ledger_resolve_scan(arm_reindented)
        assert len(h1_inside) == len(inside) and h1_outside == [], (
            "the +2 re-indent changed the scan's split — the green-arm span is not "
            f"indentation-independent: inside {len(h1_inside)} vs {len(inside)}, "
            f"outside={h1_outside!r}")

        # ---- (h1b) ONLY the GUARD line re-indented +2 --------------------------------
        # ⛔ THE BOUNDARY LINES ARE NOT SYMMETRIC (#15022 review cycle 12, P1 — MEASURED).
        # Requiring the arm's `fi` at the guard's OWN indent meant that re-indenting the
        # GUARD LINE ALONE (+2, cosmetic in bash) resolved to the `fi` of an unrelated
        # block ~68 lines later, widening the arm over the whole red reading; a live
        # `resolve_ledger` there then counted INSIDE and the pin certified GREEN on the
        # #2140 hazard. Row (h1) only re-indents the arm as a whole, so it grades nothing
        # here.
        guard_only = list(lines)
        guard_only[guard_start] = "  " + guard_only[guard_start]
        assert _green_arm_line_span(guard_only) == (guard_start, guard_end), (
            "re-indenting ONLY the guard line moved the derived arm end — the `fi` is "
            "being matched at the guard's exact indent instead of at or inside it, which "
            f"widens the arm over the red reading: "
            f"{_green_arm_line_span(guard_only)} != {(guard_start, guard_end)}")
        # …and a live resolve in the RED arm is still OUTSIDE with that re-indent.
        guard_only_text = "\n".join(
            [*guard_only[:guard_end + 1],
             'resolve_ledger "crafted" "red arm under a re-indented guard"',
             *guard_only[guard_end + 1:]]) + "\n"
        _, h1b_outside = _ledger_resolve_scan(guard_only_text)
        assert any("re-indented guard" in t for _, t in h1b_outside), (
            "a live resolve in the RED arm was counted INSIDE a green arm whose guard line "
            "alone was re-indented +2 — a false PASS on the exact hazard this pin "
            f"refuses. Got: {h1b_outside!r}")

        # ---- (h1c) the ARM-SPAN GRAMMAR, graded on every shape it tolerates -----------
        # ⛔ A TOLERANCE GRADED BY NOTHING IS THE CLASS THIS FILE FORBIDS (#15022 review
        # cycle 15, P2 — MEASURED). The scan tolerates five shapes the checked-in arm does
        # not contain, and dropping any one of their tolerances makes the derived span MOVE
        # or the arm UNREADABLE (three of the five RAISE, which is why this sentence says
        # both; an earlier cut claimed all five truncate or widen, which is false —
        # #15022 review cycle 16, P3). Reverting each tolerance left the suite at
        # `40 passed` because no crafted arm carried the shape — so each shape below is
        # inserted into the REAL arm and the SHIPPED span is asserted unmoved.
        #
        # The discrimination is by construction, not by a parallel re-derivation: the
        # assertion calls `_green_arm_line_span` itself, so deleting the tolerance (or
        # narrowing it, as `;`-only was) makes that call raise or return a moved span on
        # exactly this input. Measured reversals, one at a time: `(?:;|&)` -> `;` reds the
        # `&` row; the one-line skip deleted reds the `;` row; `fi` fullmatch -> `fi\b`
        # reds all three `case` rows; `if(?=\s|$)` -> `if\b` reds the `if)` row.
        for _label, _shape in (
            ("a one-line `if …; fi`",
             ['if [ -n "${title:-}" ]; then echo wire; fi']),
            ("a one-line `if … & fi`",
             ['if [ -n "${title:-}" ]; then echo wire & fi']),
            ("a `case` pattern spelled `fi )`",
             ['case "${VERDICT:-x}" in', '  fi ) echo wire ;;', '  * ) : ;;', 'esac']),
            ("a `case` pattern spelled `fi|other)`",
             ['case "${VERDICT:-x}" in', '  fi|other) echo wire ;;', '  * ) : ;;', 'esac']),
            ("a `case` pattern spelled `if)`",
             ['case "${VERDICT:-x}" in', '  if) echo wire ;;', '  * ) : ;;', 'esac']),
        ):
            _shaped = (list(lines[:guard_start + 1])
                       + ["  " + _s for _s in _shape]
                       + list(lines[guard_start + 1:]))
            _expected = (guard_start, guard_end + len(_shape))
            _got = _green_arm_line_span(_shaped)
            assert _got == _expected, (
                f"{_label} INSIDE the green arm moved the derived span — the tolerance "
                f"that keeps that shape neutral is gone, so the arm now truncates (a "
                f"false BLOCK) or widens over the red reading (a false PASS): "
                f"{_got} != {_expected}")
            # …and the arm it derived still TELLS the red reading apart from the green one:
            # a live resolve after the derived end is OUTSIDE, and the arm's own entry
            # points are INSIDE.
            _live = "\n".join(
                [*_shaped[:_got[1] + 1],
                 f'resolve_ledger "crafted" "after {_label}"',
                 *_shaped[_got[1] + 1:]]) + "\n"
            _live_in, _out = _ledger_resolve_scan(_live)
            assert any(_label in _t for _i, _t in _out), (
                f"a live resolve written after an arm containing {_label} was not "
                f"reported OUTSIDE it — the span this row grades is not the span the "
                f"scan uses. Got outside={_out!r}")

        # ⛔ THE ARM'S BOUNDARY IS EXCLUSIVE, AND THAT IS GRADED SEPARATELY (#15022 review
        # cycle 16, P3 — MEASURED). An earlier cut asserted `_crafted_at not in _in` here;
        # that cannot fail, because `outside` is defined as the negation of `inside` and
        # the crafted line sits one past the boundary the assertion inspects — a vacuous
        # assertion of exactly the class this file forbids. The boundary has its own row
        # instead: the arm's closing `fi` line can carry `; resolve_ledger …` in bash, and
        # it must be OUTSIDE. Under an INCLUSIVE boundary
        # (`guard_start <= i <= guard_end`) that call counts inside and this row reds.
        _on_fi = list(lines)
        _on_fi[guard_end] = _on_fi[guard_end] + '; resolve_ledger "t" "on the fi line"'
        _on_fi_span = _green_arm_line_span(_on_fi)
        assert _on_fi_span == (guard_start, guard_end), (
            "appending `; resolve_ledger …` to the arm's own `fi` line moved the derived "
            f"span: {_on_fi_span} != {(guard_start, guard_end)}")
        _on_fi_in, _on_fi_out = _ledger_resolve_scan("\n".join(_on_fi) + "\n")
        assert any("on the fi line" in _t for _i, _t in _on_fi_out), (
            "a resolve written on the arm's CLOSING `fi` line was not reported OUTSIDE the "
            "arm — the boundary is inclusive, so a red-arm resolve on that line is counted "
            f"as an entry point INSIDE it (a false PASS). Got outside={_on_fi_out!r}, "
            f"inside={_on_fi_in!r}")
        assert guard_end not in _on_fi_in, (
            "the arm's closing `fi` line was counted INSIDE the arm — the derived boundary "
            f"is inclusive. Got inside={_on_fi_in!r}")

        # ---- (h1d) a closer this scan cannot read fails LOUDLY, and says why -----------
        # ⛔ THE FAIL-CLOSED DIRECTION, GRADED (#15022 review cycle 15, P3 — MEASURED).
        # `if …; fi && echo done` and `if …; fi 2>/dev/null` are legal bash that DO close
        # the block (`bash -c 'if true; then echo y; fi && echo done'` -> `y`, `done`), but
        # this scan reads only `fi`, an optional `; …` and an optional `# …`. It therefore
        # cannot know such a line closes the arm — and it RAISES instead of spanning
        # wrongly. The row grades the raise, so the restricted grammar is measured rather
        # than claimed in a comment: widening the grammar silently would red this row, and
        # so would a change that returned a WRONG span instead of raising.
        for _closer in ("fi && echo done", "fi 2>/dev/null"):
            _loud = [ln if i != guard_end else " " * (len(ln) - len(ln.lstrip())) + _closer
                     for i, ln in enumerate(lines)]
            with pytest.raises(AssertionError, match="THIS SCAN CAN READ"):
                _green_arm_line_span(_loud)

        # ---- (h1e) a MID-LINE `if` BLOCK OPENER is REFUSED, and the refusal is TRUE -----
        # ⛔ THE REFUSAL REPLACES A SILENT SPAN COLLAPSE WITH A FALSE DIAGNOSIS (#15022
        # review cycle 17, P2 — MEASURED). `x=1 && if …; then …` opens a REAL block (bash
        # recognises a reserved word in command position, whatever its column) and this
        # line-anchored scan cannot attribute it. Before this change the opener was simply
        # not counted, so the block's own `fi` closed the ARM: MEASURED on the shape below,
        # the derived span collapsed `(48,202)` → `(48,50)`, the arm's real calls at 198-200
        # fell OUTSIDE it, and the pin reddened with "NO ledger-resolve entry point sits
        # inside the green arm" — a diagnosis measurably FALSE about that artifact.
        #
        # It is refused rather than counted because counting makes the arm's WIDTH depend on
        # the quoted-string blanking, and a hole there WIDENS the arm over the red reading:
        # a false PASS is the direction this file forbids, a loud refusal is not.
        def _line_anchored_depth_span(ls: list[str]):
            """The PRE-FIX arm rule, evaluated in-row: openers/closers at LINE START only."""
            _head = next(i for i, ln in enumerate(ls)
                         if _is_green_arm_guard(ln))
            _d, _got = 0, None
            for _j in range(_head + 1, len(ls)):
                _st = ls[_j].strip()
                if not _st or _st.startswith("#"):
                    continue
                if re.match(r"if\b", _st) and re.search(r"(?:;|&)\s*fi\b", _st):
                    continue
                if re.match(r"if(?=\s|$)", _st):
                    _d += 1
                elif re.fullmatch(r"fi\s*(?:;.*|#.*)?", _st):
                    if _d == 0:
                        _got = _j
                        break
                    _d -= 1
            return (_head, _got)

        for _label, _shape in (
            ("a mid-line `if …; then` opener whose `fi` follows on its own line",
             ['wire=1 && if [ -n "${wire}" ]; then echo tick', "fi"]),
            ("the same opener with `then` on the next line",
             ['wire=1 && if [ -n "${wire}" ]', "then echo tick", "fi"]),
        ):
            _shape_text = "\n".join(_shape) + "\n"
            _ran = _bash(_shape_text, env={}, cwd=ROOT)
            assert _ran.returncode == 0 and "tick" in _ran.stdout, (
                f"the crafted shape {_label} is not legal bash, so refusing it would be the "
                f"right answer and this row would grade nothing: rc={_ran.returncode}, "
                f"out={_ran.stdout!r}, err={_ran.stderr!r}")
            _shaped = [*lines[:guard_start + 1],
                       *(f"  {_ln}" for _ln in _shape),
                       *lines[guard_start + 1:]]
            _legacy = _line_anchored_depth_span(_shaped)
            assert _legacy[1] is not None and _legacy[1] < guard_end + len(_shape), (
                f"{_label} does not collapse the PRE-FIX line-anchored rule — this row "
                f"grades nothing: {_legacy!r}")
            with pytest.raises(AssertionError, match="MID-LINE") as _exc:
                _green_arm_line_span(_shaped)
            _msg = str(_exc.value)
            assert "NO ledger-resolve entry point" not in _msg, (
                f"{_label} was refused with the FALSE diagnosis this row exists to "
                f"replace — the message must say the SPAN is unreadable, not that the "
                f"step resolves nowhere. Got: {_msg!r}")
            assert (str(guard_start + 2) in _msg or str(guard_start + 3) in _msg), (
                f"{_label}: the refusal does not name the physical line it could not read, "
                f"so an operator cannot find the shape: {_msg!r}")

        # ---- (h1f) …and PROSE, a comment or a balanced one-liner still moves NOTHING -----
        # The refusal above is only safe because the opener it counts is a RESERVED WORD in
        # CODE: a quoted word and a `#` comment are not, and neither is an `if` balanced on
        # its own line. Mutant: reading `lines[j]` instead of `_bash_code_text(lines[j])`
        # reds every row below (each prose line then carries an unattributable opener).
        for _label, _neutral in (
            ("a mid-line `if …; fi` one-liner",
             'wire=1 && if [ -n "${wire}" ]; then echo t; fi'),
            ("a `#` comment naming an opener and a closer",
             "wire=1  # the arm's fi follows, and if it did not we would know"),
            ("single-quoted prose naming an opener",
             "echo 'the route if the dark half is stale'"),
            ("double-quoted prose naming a closer", 'echo "the fi marker is inert"'),
        ):
            _shaped = [*lines[:guard_start + 1], "  " + _neutral, *lines[guard_start + 1:]]
            _got = _green_arm_line_span(_shaped)
            assert _got == (guard_start, guard_end + 1), (
                f"{_label} INSIDE the green arm moved the derived span — quoted words and "
                f"`#` comments are not reserved words, so counting them is either a false "
                f"BLOCK (refused) or, once one is counted without its `fi`, a WIDENED arm "
                f"over the red reading (a false PASS): {_got} != "
                f"{(guard_start, guard_end + 1)}")

        # ---- (h1g) an UNCLOSED quote is unreadable, and it says so ----------------------
        _unclosed = [*lines[:guard_start + 1], '  echo "the arm continues',
                    *lines[guard_start + 1:]]
        with pytest.raises(AssertionError, match="UNMATCHED QUOTE"):
            _green_arm_line_span(_unclosed)

        # (h2) the WRAPPED `\`-continuation spelling outside the guard. Row (b) appends an
        # UNWRAPPED call, so it cannot see `_step_logical_lines` failing to join
        # continuations — the spelling this whole pin names as MEASURED.
        wrapped_outside = script + (
            "\nbash .github/scripts/auto-file-issue.sh \\\n"
            "  resolve --title crafted --body-file /dev/null\n")
        _, h2_outside = _ledger_resolve_scan(wrapped_outside)
        assert any("auto-file-issue.sh resolve" in t for _, t in h2_outside), (
            "the WRAPPED `\\`-continuation resolve spelling outside the guard went "
            "ungraded — `_step_logical_lines` is not joining continuations, so a lane "
            f"can re-introduce a red-arm resolve invisibly. Got: {h2_outside!r}")

        # ---- (i) a COMMENT naming the helper is not an ENTRY POINT ---------------------
        # A `#` line resolves nothing, so counting one is a false BLOCK on a semantics-free
        # edit (adding a doc comment) whose message asserts a live hazard that does not
        # exist. Graded here because the skip in `_ledger_resolve_scan` is otherwise
        # ungraded — and this file's own style is dense with comments naming the helper.
        comment_outside = script + (
            "\n# the green arm's three resolve_ledger calls follow\n"
            "# never call auto-file-issue.sh resolve outside the guard\n")
        _, i_outside = _ledger_resolve_scan(comment_outside)
        assert not any(t.startswith("#") for _, t in i_outside), (
            "a COMMENT naming the helper was counted as a resolve ENTRY POINT — a comment "
            f"resolves nothing, so this is a false BLOCK. Got: {i_outside!r}")

        # ---- (j) but a `\`-continued COMMENT must NOT swallow the next line ------------
        # bash ends a comment AT THE NEWLINE, so `# … \` followed by a live substrate call
        # EXECUTES that call (measured: `printf '# c \\\necho LIVE\n' | bash` prints
        # LIVE). Joining the two physical lines into one logical line made it start with
        # `#`, and the skip above then dropped a REAL red-arm resolve — a false PASS in the
        # pin whose entire purpose is to see it (#2140, #13192). This row is the non-vacuity
        # leg of (i): over-skipping is worse than the false BLOCK (i) closes.
        cont = ["        # alert-path bookkeeping (kept for the red reading) \\",
                "        bash .github/scripts/auto-file-issue.sh resolve --title x --why y"]
        cont_text = "\n".join(lines[:guard_start] + cont + lines[guard_start:]) + "\n"
        _, j_outside = _ledger_resolve_scan(cont_text)
        assert any("auto-file-issue.sh resolve" in t for _, t in j_outside), (
            "a LIVE resolve written under a `\\`-continued COMMENT was swallowed — bash "
            "ends a comment at the newline, so the next line executes. Over-skipping "
            f"comments is a false PASS, not a fix. Got: {j_outside!r}")

        # ---- (m) a QUOTED script path is the same invocation ----------------------------
        # `bash ".github/scripts/auto-file-issue.sh" resolve` closes the quote before the
        # space, so the literal substring needle missed a LIVE red-arm resolve and the pin
        # reported GREEN while the ledger was resolved under a MISMATCH — the exact #2140
        # hazard it exists to refuse (#15022 review cycle 8, P1).
        quoted = script + (
            '\nbash ".github/scripts/auto-file-issue.sh" resolve --title x --why y\n')
        _, m_outside = _ledger_resolve_scan(quoted)
        assert any("auto-file-issue.sh" in t for _, t in m_outside), (
            "a LIVE resolve with a QUOTED script path was not recognised — a literal "
            f"substring needle is hidden by the closing quote. Got: {m_outside!r}")

        # ---- (m2) a QUOTED or SPLIT VERB is the same invocation -------------------------
        # The substrate dispatches on `$1` (`.github/scripts/auto-file-issue.sh`: `local
        # cmd="${1:-}"` … `case "$cmd" in file|resolve)`), so `"resolve"` and `res"olve"`
        # resolve the ledger exactly as `resolve` does. Fixing only the QUOTED PATH left
        # these invisible: MEASURED before this row, all three read GREEN (#15022 review
        # cycle 9, P2 — the direction this file calls unacceptable).
        for spelling in (
            'bash .github/scripts/auto-file-issue.sh "resolve" --title x --why y',
            'bash .github/scripts/auto-file-issue.sh res"olve" --title x --why y',
            "bash .github/scripts/auto-file-issue.sh 'resolve' --title x --why y",
            # ⛔ AN ESCAPE OR AN EMPTY QUOTE PAIR IS STILL THE SAME TOKEN (#15022 review
            # cycle 12, P2 — MEASURED): bash strips both, the substrate sees `resolve`.
            # All four read GREEN under the per-letter quote pattern this row used to grade.
            'bash .github/scripts/auto-file-issue.sh \\resolve --title x --why y',
            'bash .github/scripts/auto-file-issue.sh r\\esolve --title x --why y',
            'bash .github/scripts/auto-file-issue.sh r""eso""lve --title x --why y',
        ):
            _, m2_outside = _ledger_resolve_scan(script + "\n" + spelling + "\n")
            assert any("auto-file-issue.sh" in t for _, t in m2_outside), (
                "a LIVE red-arm resolve spelled with a quoted/split VERB was not "
                f"recognised, so the pin reports GREEN on it: {spelling!r}. "
                f"Got: {m2_outside!r}")

        # …and each row DISCRIMINATES: the PRE-FIX needle (bare verb required) misses the
        # spelling, so restoring it reds HERE even if the scan is otherwise untouched.
        legacy_needle = re.compile(
            r"""auto-file-issue\.sh["']?\s+resolve|resolve_ledger""")
        for spelling in (
            'bash .github/scripts/auto-file-issue.sh "resolve" --title x --why y',
            'bash .github/scripts/auto-file-issue.sh res"olve" --title x --why y',
            "bash .github/scripts/auto-file-issue.sh 'resolve' --title x --why y",
        ):
            assert not legacy_needle.search(spelling), (
                f"the PRE-FIX needle also matches {spelling!r} — this row grades nothing")

        # ---- (m2b) a SECOND invocation on the same line, and a respelled PATH ----------
        # ⛔ ONLY THE FIRST SUBSTRATE CALL ON A LOGICAL LINE WAS JUDGED (#15022 review
        # cycle 13, P2 — MEASURED): `… file --title x && … resolve --title x` is an
        # ordinary second command with a literal path, and it read GREEN. The PATH was also
        # matched character-for-character, so an escaped or partially quoted path — the
        # same path to bash — read GREEN.
        _B = "bash .github/scripts/auto-file-issue.sh"
        for second in (
            f"{_B} file --title x && {_B} resolve --title x",
            f"{_B} file --title x; {_B} resolve --title x",
            f"{_B} file --title x | {_B} resolve --title x",
            "bash .github/scripts/auto-file-issue\\.sh resolve --title x",
            'bash .github/scripts/auto-file-issue.s"h" resolve --title x',
            f"{_B} $'resolve' --title x",
            # ⛔ A MID-TOKEN `$'…'` IS STILL THE VERB (#15022 review cycle 17, P3 —
            # MEASURED). Bash CONCATENATES the parts of one word, so `re$'solve'` and
            # `re$"solve"` pass `resolve` to the substrate (measured: a `bash -c` with
            # `v=re$'solve'; echo "$v"` prints `resolve`). Both read GREEN until the `$` of a
            # quoted span was normalised away before the quote strip; `origin/main`'s
            # literal needle misses them too, so this is a live fail-open closed here
            # rather than a regression.
            f"{_B} re$'solve' --title x",
            f'{_B} re$"solve" --title x',
        ):
            _, m2b_outside = _ledger_resolve_scan(script + "\n" + second + "\n")
            assert m2b_outside, (
                "a live red-arm resolve went ungraded because only the FIRST substrate call "
                f"on the line (or the exact path spelling) was judged: {second!r}. "
                f"Got: {m2b_outside!r}")

        # ---- (m2c) a metacharacter GLUED to the verb is not part of it ------------------
        # ⛔ `\S+` READ `resolve||true` AS A TOKEN (#15022 review cycle 14, P2 —
        # MEASURED). `origin/main`'s literal-substring needle RED the same artifact, so this
        # was a REGRESSION against the base commit, and not a dataflow class. The verb now
        # stops where the shell stops it.
        for glued in (
            f"{_B} resolve||true --title x",
            f"{_B} resolve>/dev/null",
            f"{_B} resolve|tee -a /tmp/x",
            f"{_B} resolve&&echo hi",
        ):
            _, m2c_outside = _ledger_resolve_scan(script + "\n" + glued + "\n")
            assert m2c_outside, (
                "a live red-arm resolve with a metacharacter glued to the verb went "
                f"ungraded — `origin/main` reds this shape: {glued!r}. "
                f"Got: {m2c_outside!r}")
        # …and the character class does NOT over-narrow: `resolve2` is not the verb.
        _, m2c_neg = _ledger_resolve_scan(script + "\n" + f"{_B} resolve2 --title x" + "\n")
        assert m2c_neg == [], (
            f"`resolve2` was read as a resolve entry point — over-match: {m2c_neg!r}")

        # ---- (m2d) a REDIRECTION between the path and the verb is NOT an argument ------
        # ⛔ MEASURED AT `c5f70841a7c64` (#15023 review, P1): `2>/dev/null` leaves argv
        # unchanged, but the token class excluded `>`/`<`, so the capture took `2` as "the
        # FIRST argument after the script path" and every row below read GREEN on the real
        # step while a recording stub at `.github/scripts/auto-file-issue.sh` printed
        # `resolve --title x`. MEASURED now: each row is seen, so the fix is graded from the
        # direction that matters — a revert to the unskipped capture greens all four.
        for redirected in (
            f"{_B} 2>/dev/null resolve --title x",
            f"{_B} </dev/null resolve --title x",
            f"{_B} 2>>/tmp/l resolve --title x",
            f"{_B} 2>&1 resolve --title x",
            'v=resolve; ' + f'{_B} 2>/dev/null "$v" --title x',
        ):
            _, m2d_outside = _ledger_resolve_scan(script + "\n" + redirected + "\n")
            assert m2d_outside, (
                "a redirection between the script path and the verb hid a live red-arm "
                "resolve — a redirection is not an argument, so argv is unchanged and "
                f"bash reaches the ledger: {redirected!r}. Got: {m2d_outside!r}")
        # …and skipping the redirection does NOT make the SAFE arm an entry point: the
        # dispatcher's `file` verb is still `file`, and a redirection target named after the
        # verb is still not the verb.
        for m2d_safe in (
            f"{_B} 2>/dev/null file --title x",
            f'{_B} 2>/dev/null file --title "resolve the drift"',
            f"{_B} >/tmp/x 2>&1 file --title x",
        ):
            _, m2d_safe_out = _ledger_resolve_scan(script + "\n" + m2d_safe + "\n")
            assert m2d_safe_out == [], (
                "the redirection skip turned the dispatcher's SAFE `file` arm into an "
                f"entry point — a false BLOCK: {m2d_safe!r}. Got: {m2d_safe_out!r}")

        # ---- (m2e) the redirection can be ATTACHED to the path, and the printf format is
        #           a TEMPLATE (#15023 review round 11, P1 — BOTH MEASURED at `b907148`).
        # The first cut of the redirection skip required `\s+` after `.sh`, so an operator
        # with NO space — legal, and the same argv — produced no match at all and the verb
        # was invisible (`…auto-file-issue.sh</dev/null resolve`: pin GREEN, recording stub
        # received `resolve --title t`). The printf model took "the operand" whenever the
        # format carried a directive and DELETED the literal text around it, so
        # `$(printf 'res%s' olve)` — bash emits exactly `resolve` — read GREEN.
        for m2e_seen in (
            f"{_B}</dev/null resolve --title t",
            f"{_B}>/dev/null resolve --title t",
            f"{_B}>>/tmp/l resolve --title t",
            # ⛔ NOT `{_B}2>/dev/null …`: `…auto-file-issue.sh2` is a DIFFERENT command word
            # to bash (the `2` attaches to the path, not to the operator), so the substrate
            # is never called — it is not a redirection-attached-to-the-path shape at all and
            # would grade nothing.
            'bash .github/scripts/auto-file-issue.sh $(printf \'res%s\' olve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(printf \'%s%s\' re solve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(printf \'re%s\' solve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(printf \'resolve%s\' \'\') --title x',
            'bash .github/scripts/auto-file-issue.sh $(printf \'%s \\n\' resolve) --title x',
        ):
            _, m2e_out = _ledger_resolve_scan(script + "\n" + m2e_seen + "\n")
            assert m2e_out, (
                "an ATTACHED redirection or a TEMPLATE printf format hid a live red-arm "
                "resolve: bash hands the substrate `resolve` as `$1` (recording stub), so "
                f"the pin certifying GREEN is the #2140 false PASS: {m2e_seen!r}. "
                f"Got: {m2e_out!r}")

        # …and the same two fixes do NOT over-block. Each of these hands the substrate a
        # first word that is NOT `resolve`, MEASURED with the recording stub:
        #   * `$(printf 'hello %s' resolve)` emits `hello resolve`, and the UNQUOTED
        #     substitution is WORD-SPLIT, so `$1` is `hello` — reding it was a false BLOCK,
        #     and it is no longer claimed as an over-block in `_expand_bindings`;
        #   * `"$resolve"` is an UNRESOLVED reference (bash passes the empty string, or
        #     aborts under `set -u`) — the class the needle's own docstring says "matches
        #     nothing", which `lstrip("$")` contradicted by turning the variable that is
        #     named after the verb INTO the verb.
        for m2e_safe in (
            'bash .github/scripts/auto-file-issue.sh $(printf \'hello %s\' resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(printf \'%s\' "hello world") --title x',
            'bash .github/scripts/auto-file-issue.sh "$resolve" --title x',
            'bash .github/scripts/auto-file-issue.sh $$resolve --title x',
            # …and a PRECISION or `%c` takes a PREFIX, so these resolve nothing and are
            # correct GREENs (#15023 review round 12, P2 — MEASURED: bash passes `res`, `r`).
            'bash .github/scripts/auto-file-issue.sh $(printf \'%.3s\' resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(printf \'%c\' resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(printf \'%.1s\' resolve) --title x',
            f"{_B}</dev/null file --title x",
        ):
            _, m2e_safe_out = _ledger_resolve_scan(script + "\n" + m2e_safe + "\n")
            assert m2e_safe_out == [], (
                "a line bash does NOT resolve on was read as a red-arm resolve — a false "
                f"BLOCK: {m2e_safe!r}. Got: {m2e_safe_out!r}")

        # ---- (m2g) a command that REDIRECTS ITS OWN STDOUT contributes no word ----------
        # ⛔ MEASURED AT `69721ca8cd59` (#15023 review round 16, P1): `_first_word_of`
        # skipped a redirection only when the redirect WAS the emitted word, so a redirect in
        # the ARGUMENT position went unseen and its other argument was folded into the verb
        # position — while bash, whose substitution captured NOTHING from that command, passed
        # the LATER command's word. Every row below read GREEN on the real pin; a recording
        # stub at `.github/scripts/auto-file-issue.sh` received `ARG1=[resolve]` under each.
        #
        # The `>&2` member is the ordinary "diagnose to stderr, then do the thing" idiom, i.e.
        # reachable by an ORDINARY edit rather than a deliberately constructed spelling, which
        # is the line this file draws between closing and declaring a false PASS.
        for m2g_seen in (
            f'{_B} "$(echo hi >/dev/null; echo resolve)" --title t',
            f'{_B} "$(echo found >&2; echo resolve)" --title t',
            f'{_B} "$(printf hi >/dev/null; echo resolve)" --title t',
            f'{_B} "$(echo hi >>/tmp/m2g.log; echo resolve)" --title t',
            f'{_B} "$(echo hi &>/dev/null; echo resolve)" --title t',
            f'{_B} "$(echo -n hi >/dev/null; echo resolve)" --title t',
            # UNQUOTED too: the fold is not a quoted-only path.
            f'{_B} $(echo hi >/dev/null; echo resolve) --title t',
            # ⛔ `N>&M` IS ONE OPERATOR, SO THE TEAR ACROSS IT WAS A SECOND ROOT (#15023 review
            # round 16, P1 — MEASURED at `11e86348`). Only `&>` was spared the `&` split, so
            # `echo hi 2>&1 >/dev/null` became `echo hi 2>` + `1 >/dev/null`: the FIRST
            # fragment reports fd 2 (not a diversion), its `hi` was prepended, and bash — which
            # sends stdout to /dev/null after the dup — handed the substrate `resolve` from the
            # NEXT command. Five shapes, each GREEN on the pin while the recording stub
            # received `ARG1=[resolve]`.
            f'{_B} "$(echo hi 2>&1 >/dev/null; echo resolve)" --title t',
            f'{_B} $(printf hi 2>&1 >/dev/null; echo resolve) --title t',
            f'{_B} $(echo hi 2>&1 >>/tmp/m2g.log; echo resolve) --title t',
            f'{_B} $(echo hi 3>&1 >/dev/null; echo resolve) --title t',
            f'{_B} $(echo hi >/dev/null 2>&1; echo resolve) --title t',
        ):
            _, m2g_out = _ledger_resolve_scan(script + "\n" + m2g_seen + "\n")
            assert m2g_out, (
                "a side-effect command that REDIRECTS ITS OWN STDOUT was folded into the verb "
                "position, hiding the later command's live red-arm resolve — bash captures "
                f"nothing from it and passes `resolve` to the substrate: {m2g_seen!r}. "
                f"Got: {m2g_out!r}")

        # …and the row DISCRIMINATES in the direction that matters: the word the pre-fix fold
        # PREPENDED is still the emitter's own argument, and reverting the diversion predicate
        # re-greens every row above rather than failing elsewhere. ⛔ MEASURED BY REVERTING,
        # NOT BY ASSERTING A HELPER'S CURRENT ANSWER (#15023 review round 16, P1): the check
        # asserts the pre-fix behaviour by disabling the predicate in place and observing the
        # rows flip, because `_emitted_word` applies the same predicate — asserting that it
        # still answers `hi` would pin the MUTANT, and would break the moment the single-command
        # path was hardened (which it is, one assertion below).
        assert _split_args(_EMITTER_RE.match("echo hi >/dev/null").group("args"))[0] == "hi", (
            "this row grades nothing unless the emitter's argument list still carries the "
            "swallowed word — it is the word the pre-fix fold prepended")
        _real_diversion = globals()["_stdout_redirected"]
        try:
            globals()["_stdout_redirected"] = lambda _c: False
            _reverted = [
                _ledger_resolve_scan(script + "\n" + _row + "\n")[1]
                for _row in (
                    f'{_B} "$(echo hi >/dev/null; echo resolve)" --title t',
                    f'{_B} "$(echo found >&2; echo resolve)" --title t',
                    f'{_B} "$(echo hi &>/dev/null; echo resolve)" --title t',
                )
            ]
        finally:
            globals()["_stdout_redirected"] = _real_diversion
        assert not any(_reverted), (
            "with the diversion predicate disabled these rows must read GREEN — otherwise they "
            "are passing for an unrelated reason and would not catch a revert: "
            f"{_reverted!r}")
        assert _stdout_redirected("echo hi >/dev/null") is True
        assert _stdout_redirected("echo found >&2") is True
        assert _stdout_redirected("echo hi &>/dev/null") is True

        # ⛔ THE TWO READERS MUST AGREE ON WHAT A SEPARATOR IS (#15023 review round 16, P1 —
        # MEASURED). Fixing the `&` tear alone turned `$(echo resolve 2>&1)` GREEN — a NEW
        # false PASS, because that row only read `resolve` through the torn fragment — so the
        # fix is the PAIR: the splitter keeps `N>&M` whole, and the single-command reader stops
        # calling its `&` a separator. Asserting both here is what makes a revert of either
        # one visible, since each silently re-greens a row in the block above.
        assert _split_commands("echo hi 2>&1 >/dev/null") == ["echo hi 2>&1 >/dev/null"], (
            "`N>&M` was torn at its `&`, so the fragment before the tear reports fd 2 and the "
            "stdout discard in the same command is never seen")
        assert _body_is_single_command("echo resolve 2>&1") is True, (
            "`2>&1` is a redirection, not a command separator — treating it as one routes a "
            "single command through the multi-command walk, which is what re-greened "
            "`$(echo resolve 2>&1)` once the splitter stopped tearing it")
        assert _body_is_single_command("a && b") is False
        assert _body_is_single_command("a & b") is False

        # ⛔ AND IT MUST NOT OVER-REACH (#15023 review round 16 — MEASURED): only fd 1 leaves
        # the pipe. `2>`/`3>` leave stdout IN it, so folding their command is CORRECT and
        # skipping it would manufacture a false BLOCK on a shape bash really resolves
        # (`$(echo resolve 2>/dev/null)` — stub: `ARG1=[resolve]`). A `>` inside quotes is
        # text, not an operator.
        #
        # ⛔ AND THE OPERATOR IS TWO CHARACTERS, NOT ONE (#15023 review round 18, P1 —
        # MEASURED). Advancing by one put the scan on the operator's SECOND `>`, where the
        # preceding character is `>` rather than a digit, so `2>>/dev/null` looked like a
        # BARE redirect and returned True while bash keeps stdout in the pipe. `2>>` is the
        # ordinary "append stderr to a log" idiom. The mirror error sat next door: `>&1`
        # duplicates fd 1 ONTO ITSELF, which is a no-op, so `>&1` must NOT divert — only
        # `>&2` / `>&3` / `>&-` do, and that is decided from the TARGET, not from the `>`.
        #
        # ⛔ LEADING ZEROS ARE fd 1 (#15023 review round 17, P2 — MEASURED): `01>` and `001>`
        # name descriptor 1; `00>` is fd 0 and `10>` is fd 10. The zeros are STRIPPED rather
        # than the run matched to a literal `"1"`.
        #
        # Every row below was diffed against bash by running the command and testing whether
        # stdout was CAPTURED — a 30-operator matrix, 0 disagreements at this head.
        for m2g_fd in ("echo resolve 2>/dev/null", "echo resolve 3>/dev/null",
                       "echo resolve 2>>/dev/null", "echo resolve 0>>/dev/null",
                       "echo resolve 10>>/dev/null", "echo resolve 2>&1",
                       "echo resolve >&1", "echo resolve 1>&1", "echo resolve 01>&1",
                       "echo resolve 0>/dev/null", "echo resolve 00>/dev/null",
                       "echo resolve 10>/dev/null", "echo resolve 3>&1",
                       "echo resolve <>/dev/null", "echo resolve {fd}>/dev/null",
                       "echo 'a > b'"):
            assert _stdout_redirected(m2g_fd) is False, (
                f"{m2g_fd!r} names a descriptor OTHER than fd 1 (or is not an operator at "
                "all): stdout still reaches the substitution, so skipping it would be a "
                "false BLOCK")
        for m2g_fd_leaves in ("echo resolve >/dev/null", "echo resolve >>/dev/null",
                              "echo resolve 1>/dev/null", "echo resolve 01>/dev/null",
                              "echo resolve 001>/dev/null", "echo resolve >|/dev/null",
                              "echo resolve &>/dev/null", "echo resolve &>>/dev/null",
                              "echo resolve >&2", "echo resolve >&-"):
            assert _stdout_redirected(m2g_fd_leaves) is True, (
                f"{m2g_fd_leaves!r} sends fd 1 out of the substitution, so bash captures "
                "nothing from it and folding its argument would be a false PASS")
        for m2g_kept in (
            f'{_B} "$(echo resolve 2>/dev/null)" --title t',
            f'{_B} "$(echo resolve 3>/dev/null)" --title t',
            f'{_B} "$(echo resolve 2>>/tmp/m2g.err)" --title t',
            f'{_B} "$(echo resolve >&1)" --title t',
            f'{_B} "$(echo resolve 2>&1)" --title t',
        ):
            _, m2g_kept_out = _ledger_resolve_scan(script + "\n" + m2g_kept + "\n")
            assert m2g_kept_out, (
                "stdout still reaches the substitution here, so bash passes `resolve` — "
                f"GREEN would be a false PASS: {m2g_kept!r}. Got: {m2g_kept_out!r}")
        # …and the mirror: when EVERY stream is discarded the substitution is empty, so this
        # is a correct GREEN (stub: `ARG1=[]`) and must not be claimed as a red-arm resolve.
        _, m2g_empty = _ledger_resolve_scan(
            script + "\n" + f'{_B} "$(echo resolve >&2)" --title t' + "\n")
        assert m2g_empty == [], (
            "`$(echo resolve >&2)` captures nothing, so bash passes NO verb — a false "
            f"BLOCK: {m2g_empty!r}")

        # ⛔ AND THE FD TEST ITSELF WAS WRONG TWICE (#15023 review round 17, P1/P2 — MEASURED
        # at `11e86348e688`). `_stdout_redirected` compared the digit run to a literal
        # `("", "1")`, which is neither the shell's rule nor the one its own docstring
        # stated, and it fired on operators that never touch fd 1 at all:
        #
        #   `$(echo resolve <>/dev/null; echo x)`      -> helper True  · bash stdout KEPT, `ARG1=[resolve]`
        #   `$(echo resolve {fd}>/dev/null; echo x)`   -> helper True  · bash stdout KEPT, `ARG1=[resolve]`
        #   `$(echo hi 01>/dev/null; echo resolve)`   -> helper False · bash stdout GONE, `ARG1=[resolve]`
        #
        # `<>` opens fd 0 for read/write; `{fd}>` allocates a RUN-TIME descriptor >= 10; and
        # `01` IS descriptor 1. So the first two were REGRESSIONS against the parent (skipping
        # the command folded a later word into the verb slot) and the third was the same
        # false PASS the block exists to close, merely spelled with a leading zero.
        #
        # UNQUOTED on purpose: quoted, `"$(echo resolve <>/dev/null; echo x)"` is ONE word
        # `resolve x`, which is NOT the verb — the unquoted form is the one bash word-splits
        # into `resolve x …` and really resolves, so it is the one that can fail open.
        for m2g_fdshape in (
            f"{_B} $(echo resolve <>/dev/null; echo x) --title t",
            f"{_B} $(echo resolve {{fd}}>/dev/null; echo x) --title t",
            f"{_B} $(echo hi 01>/dev/null; echo resolve) --title t",
            f"{_B} $(echo hi 001>/dev/null; echo resolve) --title t",
            # ⛔ round 18's two members (#15023 review round 18, P1 — MEASURED): `2>>` and
            # `>&1` both leave stdout IN the pipe, so the substitution really yields
            # `resolve` and folding nothing certifies GREEN on a live red-arm resolve.
            f"{_B} $(echo resolve 2>>/tmp/m2g.err) --title t",
            f"{_B} $(echo resolve >&1) --title t",
        ):
            _, m2g_fd_out = _ledger_resolve_scan(script + "\n" + m2g_fdshape + "\n")
            assert m2g_fd_out, (
                "an fd spelling the shell treats as descriptor 1 (or as fd 0 / a run-time "
                "fd) was mis-classified, hiding a live red-arm resolve — the recording stub "
                f"receives `resolve` as `$1`: {m2g_fdshape!r}. Got: {m2g_fd_out!r}")
        # …and the helper agrees with bash on which descriptor the operator names, in BOTH
        # directions — this is the assertion that fails if the fd test regresses either way.
        for m2g_cmd, m2g_want in (
            ("echo resolve <>/dev/null", False),        # fd 0 read/write: stdout KEPT
            ("echo resolve {fd}>/dev/null", False),     # run-time fd >= 10: stdout KEPT
            ("echo resolve 01>/dev/null", True),        # `01` IS fd 1
            ("echo resolve 001>/dev/null", True),
            ("echo resolve 1>/dev/null", True),
            ("echo resolve >/dev/null", True),
            ("echo resolve 00>/dev/null", False),       # `00` is fd 0
            ("echo resolve 10>/dev/null", False),
            ("echo resolve 2>>/dev/null", False),        # `>>` is ONE operator, fd 2
            ("echo resolve 10>>/dev/null", False),
            ("echo resolve >>/dev/null", True),          # bare `>>` IS fd 1
            ("echo resolve >&1", False),                 # fd 1 onto itself: a NO-OP
            ("echo resolve 1>&1", False),
            ("echo resolve 01>&1", False),
            ("echo resolve >&2", True),                  # really diverts stdout
            ("echo resolve >&-", True),                  # closes it
        ):
            assert _stdout_redirected(m2g_cmd) is m2g_want, (
                f"`{m2g_cmd}`: stdout "
                + ("leaves" if m2g_want else "stays in")
                + f" the pipe to bash, so the helper must say {m2g_want}")

        # ---- (m2h) a REDIRECTION is not an ARGUMENT, and not a PREFIX WORD --------------
        # ⛔ MEASURED AT `4b36dd4e492c` (#15023 review round 18, P1): `_emitted_word` returned
        # the REDIRECT as the emitted word (`_emitted_word("echo 2>/dev/null resolve") ->
        # '2>/dev/null'`), so the fold put it in verb position and the live `resolve` behind it
        # was never seen; a LEADING redirect (`2>/dev/null echo resolve`) reached no emitter at
        # all and left the verb behind `$(`. Both are RED now. Each row's bash ground truth is
        # a recording stub substituted for the substrate (`ARG1=[resolve]`).
        for m2h_seen in (
            f'{_B} $(echo 2>/dev/null resolve) --title x',
            f'{_B} $(echo 2>&1 resolve) --title x',
            f'{_B} $(printf 2>/dev/null %s resolve) --title x',
            f'{_B} $(2>/dev/null echo resolve) --title x',
            f'{_B} $(</dev/null echo resolve) --title x',
        ):
            _, m2h_out = _ledger_resolve_scan(script + "\n" + m2h_seen + "\n")
            assert m2h_out, (
                "a redirection token was folded as the emitted word, hiding the real verb — "
                f"bash hands the substrate `resolve`: {m2h_seen!r}. Got: {m2h_out!r}")
        # …and the two deciders the fix rests on, asserted directly so a revert is visible
        # even if a row above happened to pass for a different reason.
        assert _strip_redirect_tokens(["2>/dev/null", "resolve"]) == ["resolve"]
        assert _strip_redirect_tokens(["resolve", ">", "/dev/null"]) == ["resolve"]
        assert _strip_redirect_tokens(['">"', "resolve"]) == ['">"', "resolve"], (
            "a QUOTED `>` is text, not an operator — dropping it would delete a real word")

        # ⛔ THE OPERATOR SET IS BASH'S, AND A TARGET MAY BE SPACED (#15023 review round 19,
        # P1 — MEASURED at `d1386116`). `>|` (the noclobber override) and `{fd}>` were outside
        # the alternation, so the capture never started (`>| /dev/null`) or started on the fd
        # form (`{fd}>` was read AS the verb); and the leading-redirect rule required a GLUED
        # target, so `< /dev/null echo resolve` left the FILENAME in command position. All RED
        # now, each with the substrate receiving `resolve` under a recording stub.
        for m2h_op in (
            f'{_B} >| /dev/null resolve --title t',
            f'{_B} {{fd}}>/dev/null resolve --title t',
            f'{_B} $(< /dev/null echo resolve) --title t',
            f'{_B} $(2> /dev/null echo resolve) --title t',
            f'{_B} $(2>& 1 echo resolve) --title t',
            f'{_B} $(2> /dev/null printf %s resolve) --title t',
        ):
            _, m2h_op_out = _ledger_resolve_scan(script + "\n" + m2h_op + "\n")
            assert m2h_op_out, (
                "a redirect operator Bash accepts, or a SPACED redirect target, let a live "
                f"red-arm resolve through: {m2h_op!r}. Got: {m2h_op_out!r}")
        # ⛔ …AND THE LEADING-REDIRECT RULE MUST NOT MANUFACTURE A FALSE BLOCK (#15023 review
        # round 19, P2/B — MEASURED, a REGRESSION the round-18 rule introduced): stripping the
        # redirect BEFORE the diversion predicate erased an fd-1 redirect from the text and
        # folded `$(>/dev/null echo resolve)` to `resolve`, while bash captures NOTHING.
        for m2h_safe in (
            f'{_B} $(>/dev/null echo resolve) --title t',
            f'{_B} $(1>/dev/null echo resolve) --title t',
            f'{_B} $(&>/dev/null echo resolve) --title t',
            f'{_B} $(>>/dev/null echo resolve) --title t',
        ):
            _, m2h_safe_out = _ledger_resolve_scan(script + "\n" + m2h_safe + "\n")
            assert m2h_safe_out == [], (
                "the leading-redirect strip swallowed an fd-1 redirect, so a line bash does "
                f"NOT resolve on read RED — a false BLOCK: {m2h_safe!r}. Got: {m2h_safe_out!r}")

        # ⛔ A `*` WIDTH CONSUMES AN OPERAND (#15023 review round 18, P3 — MEASURED): the
        # template walker ignored it and folded `printf %*s 7 resolve` to `7sresolves`, while
        # bash prints `resolve` and hands it over (stub: `ARG1=[resolve]`).
        assert _printf_template("%*s", ["7", "resolve"]) == "resolve"
        assert _printf_template("%.*s", ["3", "resolve"]) == "res"
        _, m2h_star = _ledger_resolve_scan(
            script + "\n" + f'{_B} "$(printf %*s 7 resolve)" --title x' + "\n")
        assert m2h_star, "a `*` width hid a live red-arm resolve — bash passes `resolve`"

        # ⛔ THE PREFIX WORD IS MATCHED BY BASE NAME AND ITS `--` IS CONSUMED (#15023 review
        # round 18, P3 — MEASURED): `$(/usr/bin/env echo resolve)` and
        # `$(env -- echo resolve)` read GREEN while bash passed `resolve`, and the docstring
        # advertises `$(/bin/echo resolve)` as decidable. ⛔ AND `echo -- resolve` MUST STAY
        # GREEN — `--` there is the EMITTER's argument, which prints as `-- resolve`.
        for m2h_pre in (
            f'{_B} $(/usr/bin/env echo resolve) --title x',
            f'{_B} $(env -- echo resolve) --title x',
        ):
            _, m2h_pre_out = _ledger_resolve_scan(script + "\n" + m2h_pre + "\n")
            assert m2h_pre_out, (
                f"a qualified/`--` prefix hid a live red-arm resolve: {m2h_pre!r}")
        _, m2h_dash = _ledger_resolve_scan(
            script + "\n" + f'{_B} $(echo -- resolve) --title x' + "\n")
        assert m2h_dash == [], (
            "`echo -- resolve` prints `-- resolve`, so `$1` is `--` — a false BLOCK: "
            f"{m2h_dash!r}")

        # ---- (m2f) a RESPELled CALL to a resolving helper is still a call -----------------
        # ⛔ THE HELPER NAME WAS SEARCHED ON THE RAW LINE (#15023 review round 11, P1 —
        # MEASURED). A backslash is removed before bash's command lookup, so
        # `hoist_probe` spelled `hoist_prob\e` calls the helper; the definition's span was
        # correctly inert, but the CALL was invisible and the pin read GREEN while the
        # recording stub received `resolve --title t`. The verb needle was explicitly fixed
        # for this spelling class (#15022 cycle 12) and the helper needle re-introduced it,
        # so the name is now searched on the SAME flattened line the verb is.
        for m2f in (
            'hoist_probe() {\n  bash .github/scripts/auto-file-issue.sh resolve --title t\n}\n'
            'hoist_prob\\e "$drift_title" "RED-ARM"',
            'hoist_probe() {\n  bash .github/scripts/auto-file-issue.sh resolve --title t\n}\n'
            'hoist_"probe" "$drift_title" "RED-ARM"',
            # ⛔ AND THE `$'…'` SPELLING (#15023 review round 14, P1 — MEASURED). The first
            # cut of THIS row's fix stripped quotes and backslashes but did not decode
            # ANSI-C, so it built `hoist_prox65` from `hoist_prob$'\x65'` — GREEN while the
            # stub received `resolve --title t`. Both readers now go through `_flatten`.
            'hoist_probe() {\n  bash .github/scripts/auto-file-issue.sh resolve --title t\n}\n'
            'hoist_prob$\'\\x65\' "$drift_title" "RED-ARM"',
        ):
            _, m2f_out = _ledger_resolve_scan(script + "\n" + m2f + "\n")
            assert m2f_out, (
                "a resolving helper was CALLED through a respelled name and went ungraded "
                "— bash resolves the backslash/quotes out before the command lookup, so "
                f"the red arm really resolves the ledger: {m2f!r}. Got: {m2f_out!r}")

        # ---- (m2h) an UNFOLDED SUBSTITUTION in the verb slot is skipped, and the two
        #           operator spellings that were missing (#15023 review round 17, P1).
        # ⛔ MEASURED at `bbb81346c3a9` with a recording stub at
        # `.github/scripts/auto-file-issue.sh`: the pin read GREEN on every row below while
        # bash handed the substrate `resolve` as `$1`. The capture stopped at the
        # substitution's own `(` and took the fragment `$` as "the FIRST argument after the
        # path" — and `$` is the one token that can never equal `resolve`, so the class failed
        # OPEN rather than closed. An unquoted empty substitution contributes no word, which
        # is why the fix skips the span instead of failing closed on it — and why the QUOTED
        # spelling (which does contribute one empty word) is the DECLARED over-block below.
        for m2h in (
            f'{_B} $(echo -n) resolve --title t',
            f'{_B} $(echo) resolve --title t',
            f'{_B} $(printf) resolve --title t',
            f"{_B} $(printf '%s' '') resolve --title t",
            f'{_B} $(true) resolve --title t',
            f'{_B} $(:) resolve --title t',
            f'{_B} >|/tmp/f resolve --title t',
            f'{_B} {{v}}>/tmp/f resolve --title t',
            # one level of NESTING, which `[^)]*` could not read (it backtracked to the
            # pre-fix fragment-`$` capture and read GREEN — MEASURED, review round 17)
            f'{_B} $(echo $(echo -n)) resolve --title t',
            f'{_B} $(echo "$(true)") resolve --title t',
            f'{_B} $(printf %s "$(echo -n)") resolve --title t',
        ):
            _, m2h_out = _ledger_resolve_scan(script + "\n" + m2h + "\n")
            assert m2h_out, (
                "a verb after an unfolded substitution (or after the noclobber/`{v}` "
                "redirection spellings) went ungraded — bash word-splits the empty "
                f"substitution away and really resolves: {m2h!r}. Got: {m2h_out!r}")
        # …and skipping it does NOT make a SAFE arm an entry point: the next word is still
        # the verb, and an undecidable body's OUTPUT is still not read (the declared residual).
        for m2h_safe in (
            f'{_B} $(echo -n) file --title x',
            f'{_B} $(echo -n) file --title "resolve the drift"',
            f'{_B} >|/tmp/f file --title x',
            f'{_B} {{v}}>/tmp/f file --title x',
            f"{_B} '$(printf -v v %s resolve)' --title x",
            f'{_B} $(cat /tmp/verb) --title x',
            # ⛔ ARITHMETIC EXPANSION ALWAYS EMITS A NUMBER, so the verb is NOT `resolve`
            # (stub: `[1]` / `[3]`) and GREEN is the correct verdict — the first cut of the
            # skip arm read RED here, a false BLOCK on ordinary shell (#15023 review round 17,
            # cycle 2 — MEASURED). The `(?!\()` guard is what keeps the arm off `$((`.
            f'{_B} $((1)) resolve --title t',
            f'{_B} $((1+2)) resolve --title t',
        ):
            _, m2h_safe_out = _ledger_resolve_scan(script + "\n" + m2h_safe + "\n")
            assert m2h_safe_out == [], (
                "skipping an unfolded substitution turned a call whose verb is NOT "
                f"`resolve` into an entry point — a false BLOCK: {m2h_safe!r}. "
                f"Got: {m2h_safe_out!r}")

        # ---- (m2h-declared) the THREE shapes the skip cannot see, and the ONE over-block
        #           it creates — graded as DECLARED, not silently left either way.
        # Each row below was MEASURED against a recording stub. The three GREENs are the OPEN
        # SHAPES declared in the comment above `_SUBSTRATE_CALL_RE`: a `)` inside quoted text
        # (the quote is gone by the time the regex runs) and composition inside one word. The
        # RED is the over-block: a QUOTED empty substitution hands bash an empty `$1`, so the
        # pin over-blocks the safe direction — the file accepts that direction only when
        # stated, which is what this row does.
        for m2h_declared_green in (
            f"{_B} $(true 'x)') --title t",
            f"{_B} $(printf '%s' ')x' >/dev/null) --title t",
            f'{_B} $(true \\)) --title t',
            f'{_B} $(echo $(echo $(echo -n))) resolve --title t',
            f'{_B} re$(echo -n)solve --title t',
            f'{_B} {{resolve,}} --title t',
            # ⛔ PATHNAME (GLOB) EXPANSION OF THE PATH WORD (#15023 review round 22, P2/A —
            # MEASURED): bash expands each of these to `auto-file-issue.sh` and the substrate
            # really receives `resolve` (recording stub `ARGV: [resolve] [--title] [t]`),
            # while this lexical reader matches no call at all. Graded GREEN as DECLARED — the
            # same class as `{resolve,}` one row up, and it needs the DIRECTORY's contents.
            'bash .github/scripts/auto-file-issue.s? resolve --title t',
            'bash .github/scripts/auto-file-issue.[s]h resolve --title t',
            'bash .github/scripts/auto-file-issue.?h resolve --title t',
        ):
            _, m2h_declared_out = _ledger_resolve_scan(
                script + "\n" + m2h_declared_green + "\n")
            assert m2h_declared_out == [], (
                "a DECLARED gap started being caught (or stopped being GREEN for an "
                "unrelated reason) — the declaration above names this shape: "
                f"{m2h_declared_green!r}. Got: {m2h_declared_out!r}")
        # …and the OTHER direction: every one of these hands bash a `$1` that is NOT
        # `resolve` (stub output is quoted beside each), so GREEN would be correct and the
        # pin reads RED. Graded so a quote-aware fix flips the rows and the prose together.
        for m2h_overblock, m2h_stub in (
            (f'{_B} "$(echo -n)" resolve --title t', "ARGV: [] [resolve]"),
            (f'{_B} "$(true)" resolve --title t', "ARGV: [] [resolve]"),
            (f"{_B} '$(echo -n)' resolve --title t", "ARGV: [$(echo -n)] [resolve]"),
            (f"{_B} '$(true)' resolve --title t", "ARGV: [$(true)] [resolve]"),
            (f'{_B} $(cat f) resolve --title t', "ARGV: [<file body>] [resolve]"),
        ):
            _, m2h_ob_out = _ledger_resolve_scan(script + "\n" + m2h_overblock + "\n")
            assert m2h_ob_out, (
                "a DECLARED over-block is gone — bash's `$1` is not `resolve` here (stub: "
                f"{m2h_stub}), so GREEN is the correct verdict and this row documents that "
                "the pin takes RED instead; if the skip learns the quote, rewrite the "
                f"declaration above with it. {m2h_overblock!r} → {m2h_ob_out!r}")

        # ---- (m3) the RED arm's own `file` call is NOT an entry point ----------------
        # The needle's verb must be the FIRST argument. A `.*?resolve` shape matched
        # `bash …/auto-file-issue.sh file --title "resolve the drift" …`, so a legitimate
        # title word reddened the pin — a NEW false BLOCK (#15022 review cycle 10, P3).
        # Both spellings are graded so the loose shape cannot come back.
        for file_call in (
            'bash .github/scripts/auto-file-issue.sh file --title "$title" --body-file "$body"',
            'bash .github/scripts/auto-file-issue.sh file --title "resolve the drift" '
            '--body-file "$body"',
        ):
            _, m3_outside = _ledger_resolve_scan(script + "\n" + file_call + "\n")
            assert m3_outside == [], (
                "a `file` invocation was counted as a ledger-RESOLVE entry point — the "
                "needle is over-matching prose instead of requiring the verb to be the "
                f"FIRST argument, which is a false BLOCK: {file_call!r}. "
                f"Got: {m3_outside!r}")
        # …and the real step's own `file` call is not counted either.
        assert all(" file " not in t for _, t in outside), (
            "the checked-in step's `file` call is being read as a resolve entry point: "
            f"{outside!r}")

        # ---- (m3b) a helper MENTION on a non-comment line is not a call ------------------
        # `echo "resolve_ledger: no ledger on a red reading"` red the pin before the
        # helper alternative learned to tell a call from a labelled mention (#15022 review
        # cycle 12, P3 — MEASURED).
        for mention in (
            'echo "resolve_ledger: no ledger on a red reading" >&2',
            'resolve_ledger_note=1',
        ):
            _, m3b_outside = _ledger_resolve_scan(script + "\n" + mention + "\n")
            assert m3b_outside == [], (
                f"a helper MENTION was read as a call — false BLOCK: {mention!r}. "
                f"Got: {m3b_outside!r}")
        # …and a real CALL is still counted, so the rule is not vacuous.
        _, m3b_call = _ledger_resolve_scan(script + '\nresolve_ledger "t" "w"\n')
        assert m3b_call, "a real `resolve_ledger` call went ungraded — the rule is vacuous"
        # …including a helper name SPLIT BY AN EMPTY QUOTE PAIR (#15022 review cycle 12,
        # P2 — MEASURED): bash passes `resolve_ledger` as the command, so this is a live
        # resolve.
        _, m3b_split = _ledger_resolve_scan(script + '\nresolve_"ledger" "t" "w"\n')
        assert m3b_split, (
            "a helper call split by an empty quote pair (`resolve_\"ledger\"`) went "
            f"ungraded — bash runs `resolve_ledger`. Got: {m3b_split!r}")

        # ---- (m3c) `_RESOLVE_HELPER_RE` IS GRADED — the SOURCED-LIBRARY route ----------
        # ⛔ IT WAS UNGRADED (#15023 review round 22, P3/B — MEASURED): neutering the regex
        # left the whole suite green, because `resolver_names` — built from the step's OWN
        # `resolve_ledger() { … }` definition — masks it on every row above. The regex is the
        # only arm that catches the helper when the step does NOT define it: the substrate
        # supports library-only sourcing (`AUTO_FILE_LIB_ONLY=1 source .github/scripts/
        # auto-file-issue.sh`), which brings `resolve_ledger` in WITHOUT a definition in the
        # step text. So the row strips the definition, writes a call on the RED arm, and
        # requires it to be counted. Restoring the neutered regex greens THIS row.
        _def_start_, _def_end_ = _bash_fn_char_span(script, "resolve_ledger")
        _sourced_ = script[:_def_start_] + script[_def_end_:]
        assert "resolve_ledger() {" not in _sourced_, (
            "the crafted input still carries the helper's own definition, so this row would "
            "grade `resolver_names` instead of `_RESOLVE_HELPER_RE` — it would be vacuous")
        _, _sourced_out = _ledger_resolve_scan(
            _sourced_ + '\nresolve_ledger "t" "w"\n')
        assert _sourced_out, (
            "a `resolve_ledger` call went ungraded once the step no longer DEFINES it — that "
            "is exactly the library-sourced route `_RESOLVE_HELPER_RE` exists for, and with "
            f"the regex neutered it reads GREEN: {_sourced_out!r}")
        # …and the regex is the ARM that did it, asserted directly so the row cannot pass by
        # some other route: the normalised helper call must be a ledger resolve with NO env
        # (so `resolver_names` cannot have contributed it), and a labelled MENTION must not.
        assert _is_ledger_resolve('resolve_ledger "t" "w"'), (
            "`_is_ledger_resolve` does not see a bare `resolve_ledger` call — the sourced-"
            "library route has no arm at all, which is the fail-open direction")
        assert not _is_ledger_resolve('echo "resolve_ledger: no ledger on a red reading"'), (
            "a labelled MENTION of the helper is read as a call — a false BLOCK")

        # ---- (m4) a word SPLIT across a `\` continuation is the same word ----------------
        # Bash DELETES the backslash-newline pair, so `resolve_\` newline `ledger` RUNS
        # `resolve_ledger` and `res\` newline `olve` passes the verb `resolve` to the
        # substrate. A joiner that substituted a SPACE instead reported GREEN on both — a
        # false PASS (#15022 review cycle 11, P2 — MEASURED).
        for split in (
            'resolve_\\\nledger "crafted" "split across a continuation"',
            'bash .github/scripts/auto-file-issue.sh res\\\nolve --title x --why y',
            'bash .github/scripts/auto-file-issue.sh r\\\nesolve --title x --why y',
        ):
            _, m4_outside = _ledger_resolve_scan(script + "\n" + split + "\n")
            assert m4_outside, (
                "a ledger resolve SPLIT across a `\\` continuation went ungraded — "
                "the joiner is not deleting the pair the way bash does, so a live "
                f"red-arm resolve reads GREEN: {split!r}. Got: {m4_outside!r}")
        # …the input discriminates: the SPACE-substituting joiner (the pre-fix shape) does
        # not reconstruct either token, so restoring it reds HERE.
        for split in (
            'resolve_\\\nledger "x" "y"',
            'bash .github/scripts/auto-file-issue.sh res\\\nolve --title x',
        ):
            joined = " ".join(split.replace("\\\n", " ").split())
            assert not _is_ledger_resolve(joined), (
                f"the SPACE-substituting joiner also reconstructs {split!r} — this row "
                "grades nothing")
        # …the checked-in step's own wrapped style still reads as one separated line.
        wrapped_probe = "bash .github/scripts/auto-file-issue.sh \\\n  resolve --title x"
        _, m4c_outside = _ledger_resolve_scan(script + "\n" + wrapped_probe + "\n")
        assert m4c_outside, (
            "the step's OWN wrapped substrate spelling is no longer read as a resolve "
            f"entry point — the joiner over-corrected. Got: {m4c_outside!r}")

        # ---- (v) a VERB or PATH held in a VARIABLE / a `$(echo …)` verb -----------------
        # #15022 closed every spelling written with LITERAL characters and declared what was
        # left at `_is_ledger_resolve`: *"a verb built by COMMAND SUBSTITUTION (`$(echo
        # resolve)`) and a verb or path held in a VARIABLE need dataflow analysis, which is
        # #15023's scope"*. The gap was LIVE, not theoretical — MEASURED on BOTH bases this
        # branch has had: at `origin/main` the first row below left the whole pin GREEN
        # (**40 passed**), and on this branch's own library-route cut it was STILL GREEN
        # (**52 passed**), while bash really resolved the ledger on the reading that says the
        # drift is real. Two independent residual classes lived in the same docstring; row
        # (s) closes the library routes and this row closes the dataflow half.
        #
        # ⛔ THE NAMES ARE CHOSEN NOT TO COLLIDE WITH THE ARTIFACT (#15022 review cycle 11,
        # P2 — the `bookkeep` lesson). A binding this row invents could already exist in the
        # step, and the crafted input would then grade a shape it does not describe.
        for _n in ("verb_probe", "path_probe", "chain_probe", "link_probe",
                   "helper_probe", "benign_probe", "prose_probe", "route_probe",
                   "cmd_probe"):
            assert not re.search(rf"\b{_n}\b", script), (
                f"the crafted variable name {_n!r} already occurs in the step — the input "
                "this row grades would not be the shape it claims")
        for var_mutant in (
            # the verb bound on an EARLIER line — the shape an ordinary edit produces
            'verb_probe=resolve\n'
            'bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x --why y',
            # …and on the SAME line, the other half of the same class
            'verb_probe=resolve; '
            'bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x --why y',
            # a CHAIN of two links, so a depth-1 expansion is not enough
            'link_probe=resolve\nchain_probe="$link_probe"\n'
            'bash .github/scripts/auto-file-issue.sh "$chain_probe" --title x --why y',
            # the braced reference form
            'verb_probe=resolve\n'
            'bash .github/scripts/auto-file-issue.sh "${verb_probe}" --title x --why y',
            # the PATH in a variable — the other half of #15022's residual wording
            'path_probe=.github/scripts/auto-file-issue.sh\n'
            'bash "$path_probe" resolve --title x --why y',
            # the HELPER name in a variable
            'helper_probe=resolve_; helper_probe+="ledger"; "$helper_probe" "t" "w"',
            # the verb produced by the one DECIDABLE substitution shape
            'bash .github/scripts/auto-file-issue.sh $(echo resolve) --title x --why y',
            # ⛔ THE FOLD MUST REACH A SUBSTITUTION THAT ARRIVES THROUGH A BINDING
            # (#15023 review, P2 — MEASURED). The fold used to run once, before the variable
            # pass, so this shape read GREEN even though both classes it joins were called
            # closed. And the value used to be truncated at whitespace, so `v` bound
            # `$(echo` and `v=" resolve"` bound the EMPTY string.
            'verb_probe=$(echo resolve)\n'
            'bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x --why y',
            'verb_probe=" resolve"\n'
            'bash .github/scripts/auto-file-issue.sh $verb_probe --title x --why y',
            # ⛔ PARAMETER-EXPANSION DEFAULTS are decidable from the text, not interpreter
            # work, so leaving them GREEN while the docstring said "closed" was an
            # over-claim (#15023 review, P2 — MEASURED).
            'bash .github/scripts/auto-file-issue.sh "${verb_probe:-resolve}" --title x',
            'bash .github/scripts/auto-file-issue.sh "${verb_probe:=resolve}" --title x',
            # ⛔ `${NAME:=word}` AT ASSIGNMENT POSITION, NOT ONLY AT THE CALL SITE (#15023
            # review cycle 4, P2 — MEASURED). POSIX assigns there, so a LATER `"$NAME"`
            # carries the verb: `bash -c 'resolve(){ echo HIT; }; : "${v:=resolve}"; "$v"'`
            # prints HIT. `_subst_default` returned the default and dropped the assignment,
            # so this row read GREEN end-to-end (`_ledger_resolve_scan` → `outside == []`)
            # while the substrate really resolved the ledger.
            ': "${verb_probe:=resolve}"; '
            'bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x --why y',
            # ⛔ THE BARE `=` IS THE SAME CLASS AND ASSIGNS TOO (#15023 review cycle 5, P2 —
            # MEASURED). `${parameter=word}` assigns when the parameter is UNSET, so
            # `bash -ec ': "${v=resolve}"; auto-file-issue.sh "$v" --title x'` hands the
            # substrate `resolve --title x` — a recording stub on PATH says so, and `bash
            # -ec` with `-u` confirms the parameter really is set afterwards. Closing the
            # `:=` spelling of "this expansion assigns" left this one GREEN, one operator
            # away, so the class was closed for one spelling and open for its twin.
            # `:-` stays out on purpose: bash does not assign there (stub receives an empty
            # `$1`), and folding it would be a NEW false block.
            ': "${verb_probe=resolve}"; '
            'bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x --why y',
            # ⛔ THE ALTERNATE AND MESSAGE OPERATORS (#15023 review cycle 5, P2 — MEASURED).
            # `${parameter+word}` expands to `word` when the parameter is SET (empty counts),
            # `${parameter:+word}` when it is set and NON-NULL, and `${parameter:?word}` to
            # the VALUE (the message is only used when it aborts). All three carry the verb
            # into `$1` while `_PARAM_DEFAULT_RE`'s `(:?[-=])` class matched none of them.
            'verb_probe=; '
            'bash .github/scripts/auto-file-issue.sh "${verb_probe+resolve}" --title x --why y',
            'verb_probe=1; '
            'bash .github/scripts/auto-file-issue.sh "${verb_probe:+resolve}" --title x --why y',
            'verb_probe=resolve; '
            'bash .github/scripts/auto-file-issue.sh "${verb_probe:?boom}" --title x --why y',
            # the substituion's OWN argument list may carry more than the verb; bash's word
            # splitting still hands the substrate `resolve` as `$1` (#15023 review, P3)
            'bash .github/scripts/auto-file-issue.sh $(echo resolve --title x) --why y',
            # `printf '%s'` is the same emission as `echo`; the pattern must survive the
            # quote strip that runs before the fold (#15023 review, P3 — the `'` made the
            # alternative unreachable).
            'bash .github/scripts/auto-file-issue.sh $(printf %s resolve) --title x',
            # ⛔ bash CONCATENATES ADJACENT QUOTED SEGMENTS, so these are the single word
            # `resolve` (#15023 review cycle 4, P2 — a REGRESSION a tokeniser introduced:
            # each quoted run was taken as its own token, so `"res""olve"` folded to `res`
            # and the red-arm resolve read GREEN).
            'bash .github/scripts/auto-file-issue.sh $(echo "res""olve") --title x',
            "bash .github/scripts/auto-file-issue.sh $(echo 'res''olve') --title x",
            'bash .github/scripts/auto-file-issue.sh $(printf \'%s\' "res""olve") --title x',
            # ⛔ THE MIXED FORMAT IS NO LONGER AN OVER-BLOCK — IT WAS A FALSE BLOCK
            # (#15023 review round 11, P1 — MEASURED). The format is a TEMPLATE: bash emits
            # `hello resolve`, the unquoted substitution is word-split, and `$1` is `hello`,
            # so reding the line was wrong. `_printf_template` now computes the emitted word,
            # which ALSO closed four live false PASSes in the other direction
            # (`$(printf 'res%s' olve)` and friends emit `resolve`). Graded as a CORRECT
            # GREEN below, beside the other safe rows.
            #
            # ⛔ THE ORDINARY `printf` FORMATS (#15023 review cycle 4, P2 — MEASURED).
            # Pinning the format to exactly `%s` left `$(printf '%s\n' resolve)` — the
            # spelling anyone would write — GREEN while bash handed the substrate
            # `resolve`: a false PASS in the one direction this pin exists to refuse.
            'bash .github/scripts/auto-file-issue.sh $(printf \'%s\\n\' resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(printf \'%s \' resolve) --title x',
            # a format with NO directive IS the output (`printf 'resolve'` prints resolve)
            'bash .github/scripts/auto-file-issue.sh $(printf resolve) --title x',
            # …and the same through the backtick spelling and through a binding
            'bash .github/scripts/auto-file-issue.sh `printf \'%s\\n\' resolve` --title x',
            'verb_probe=$(printf \'%s\\n\' resolve)\n'
            'bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x',
            # ⛔ `` `cmd` `` IS `$(cmd)` TO BASH (#15023 review — MEASURED). Folding only the
            # `$(` spelling left the older one GREEN on the real step, through BOTH routes:
            # the verb in a binding, and the verb in command position. One decider, two
            # spellings — normalised in `_fold_substitutions`, graded here and end to end.
            'verb_probe=`echo resolve`\n'
            'bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x --why y',
            'bash .github/scripts/auto-file-issue.sh `printf %s resolve` --title x',
            # ⛔ THE SELF-REFERENTIAL REBIND AND THE APPEND IDIOM (#15023 review cycle 2,
            # P2 — MEASURED). Storing the value RAW left both GREEN: a value naming its own
            # variable can never converge through a bounded expansion on the CALL line, and
            # `+=` was not matched by `_ASSIGNMENT_RE` at all. Both are ordinary bash.
            'route_probe=af_; route_probe="${route_probe}resolve"; "$route_probe" t w',
            'cmd_probe=af_; cmd_probe+="resolve"; "$cmd_probe" t w',
            # an `echo` whose leading OPTION is consumed before the emitted word
            'bash .github/scripts/auto-file-issue.sh $(echo -n resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(echo -ne resolve) --title x',
            # ⛔ A LEADING COMMAND THAT EMITS NOTHING (#15023 review, P1 — MEASURED).
            # Walking only the FIRST command prepended nothing, so the captured token stayed
            # `$(cd` and the pin read GREEN on a live red-arm resolve. The walk continues to
            # the first command that emits a usable word.
            'bash .github/scripts/auto-file-issue.sh $(cd /tmp && echo resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(true; echo resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(: ; echo resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(echo >/dev/null; echo resolve) --title x',
            # ⛔ AN EMITTER BEHIND A PREFIX WORD OR GROUP OPENER (#15023 review, P2 —
            # MEASURED). Requiring the emitter at word 0 left all of these GREEN while bash
            # handed the substrate `resolve`. None of the prefixes changes what is printed.
            'bash .github/scripts/auto-file-issue.sh $(command echo resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(builtin echo resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $( { echo resolve; } ) --title x',
            'bash .github/scripts/auto-file-issue.sh $( (echo resolve) ) --title x',
            'bash .github/scripts/auto-file-issue.sh $(x=1 echo resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(if true; then echo resolve; fi) --title x',
            'bash .github/scripts/auto-file-issue.sh $(for i in 1; do echo resolve; done) --title x',
            'bash .github/scripts/auto-file-issue.sh $(eval echo resolve) --title x',
            # ⛔ `-n` MAKES THE ROW GRADE THE BASENAME RULE (#15023 review cycle 8, P2).
            # Without it the printf/bare fallback returns the same `resolve`, so reverting
            # the `cmd.rsplit("/", 1)[-1] == "echo"` basename test to `cmd == "echo"`
            # left the row RED for an unrelated reason. With the option present the two
            # rules disagree: the basename rule skips `-n` and folds to `resolve` (RED),
            # while an exact `cmd == "echo"` misses the option skip and folds to `-n`
            # (GREEN on a live red-arm resolve — MEASURED).
            'bash .github/scripts/auto-file-issue.sh $(/bin/echo -n resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(/bin/echo resolve) --title x',
            # ⛔ THE STANDARD NO-OP PREFIX COMMANDS (#15023 review, P2 — MEASURED): `env`,
            # `time`, `nohup` and `nice` do not change what the emitter prints, and their
            # OWN options/assignments were leaving the emitter unmatchable.
            'bash .github/scripts/auto-file-issue.sh $(env echo resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(env FOO=1 echo resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(env -i echo resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(time -p echo resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(nohup echo resolve) --title x',
            # ⛔ AN EMPTY printf OPERAND IS DROPPED BY BASH (#15023 review, P2 — MEASURED):
            # the echo branch had the skip, the printf branch did not.
            'bash .github/scripts/auto-file-issue.sh $(printf \'%s\\n\' \'\' resolve) --title x',
            # a substitution nested inside the emitting one
            'bash .github/scripts/auto-file-issue.sh $(echo "$(echo resolve)") --title x',
            # ⛔ A MULTI-COMMAND BODY IN THE VERB POSITION (#15023 review, P1 — MEASURED,
            # a REGRESSION the first cut of the multi-command guard introduced). Leaving the
            # span wholly unfolded hid the verb behind `$(`, so these read GREEN while bash
            # dispatched `resolve`. The fold is now ADDITIVE: the first command's emitted
            # word is PREPENDED and the body kept, so nothing is deleted and the verb is
            # visible.
            'bash .github/scripts/auto-file-issue.sh $(echo resolve; echo x) --title x',
            'bash .github/scripts/auto-file-issue.sh $(echo resolve && true) --title x',
            'bash .github/scripts/auto-file-issue.sh $(echo resolve;) --title x',
            # ⛔ `printf` CONSUMES `--` (unlike `echo`, which PRINTS it) (#15023 review,
            # P2 — MEASURED): `$(printf -- '%s\n' resolve)` emits `resolve`.
            'bash .github/scripts/auto-file-issue.sh $(printf -- \'%s\\n\' resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(printf -- resolve) --title x',
            # ⛔ BASH DROPS AN EMPTY WORD (#15023 review, P2 — MEASURED): `$(echo ''
            # resolve)` hands the substrate `resolve`.
            'bash .github/scripts/auto-file-issue.sh $(echo \'\' resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(echo "" resolve) --title x',
            # ⛔ THE EMITTER'S OWN OPTION, EMPTY WORD OR FORMAT HELD IN A BINDING (#15023
            # review cycle 9, P2 — MEASURED, all four were LIVE false PASSes at the head
            # that declared the dataflow closed). `_emitted_word` classified `words[0]` by
            # its SPELLING, so `"$fmt_probe"` carried no `%` and was returned as the
            # emitted word — the fold then DELETED the operand bash really passes. Ground
            # truth is a recording stub on `PATH`, not a reading of the code:
            #
            #     fmt_probe=%s;  … auto-file-issue.sh $(printf "$fmt_probe" resolve) …
            #         -> STUB GOT: resolve --title x
            #     opt_probe=-n;  … auto-file-issue.sh $(echo   "$opt_probe" resolve) …
            #         -> STUB GOT: resolve --title x
            #     e_probe=;      … auto-file-issue.sh $(echo   "$e_probe"   resolve) …
            #         -> STUB GOT: resolve --title x
            #     fl_probe=--;   … auto-file-issue.sh $(printf "$fl_probe" %s resolve) …
            #         -> STUB GOT: resolve --title x
            #
            # The classifier now reads the VALUE (`_decided_word`) for all three
            # classifications — option, empty word, printf format — because the mirror of
            # this file's cycle-1 fix is that a binding arriving INSIDE the substitution's
            # argument list is still a binding.
            'fmt_probe=%s\n'
            'bash .github/scripts/auto-file-issue.sh $(printf "$fmt_probe" resolve) --title x',
            'opt_probe=-n\n'
            'bash .github/scripts/auto-file-issue.sh $(echo "$opt_probe" resolve) --title x',
            'e_probe=\n'
            'bash .github/scripts/auto-file-issue.sh $(echo "$e_probe" resolve) --title x',
            'fl_probe=--\n'
            'bash .github/scripts/auto-file-issue.sh $(printf "$fl_probe" %s resolve) --title x',
            # ⛔ `$'…'` IS ANSI-C QUOTING, SO ITS ESCAPES ARE THE WORD (#15023 review
            # cycle 10, P2 — MEASURED). `$'resolve'` was always caught; the ESCAPE
            # spellings were not, and read GREEN while bash handed the substrate `resolve`
            # (`STUB GOT: resolve --title x`). The pre-fix model in this test does not
            # decode them, which is what makes these rows grade the decoder rather than a
            # literal in the text.
            "bash .github/scripts/auto-file-issue.sh $'\\x72esolve' --title x",
            "bash .github/scripts/auto-file-issue.sh $'\\162esolve' --title x",
            "bash .github/scripts/auto-file-issue.sh re$'\\x73olve' --title x",
            # ⛔ ABOVE 0x7FFFFFFF A `\U` ESCAPE EMITS **NOTHING**, SO THE WORD IS `resolve`
            # (#15023 review cycle 12, P1 — MEASURED). Keeping the escape verbatim read
            # GREEN while bash passed `resolve`; the sweep is 0x7FFFFFFF → 6 bytes,
            # 0x80000000…0xFFFFFFFF → 0 bytes.
            "bash .github/scripts/auto-file-issue.sh $'resolve\\Uffffffff' --title x",
            # ⛔ AND THE THREE BYTE-SEMANTICS RULES OF `_decode_ansi_c` WERE GRADED BY
            # NOTHING (#15023 review round 23, P2/B — MEASURED: reverting any of them left
            # the whole suite green, and TWO of the three reopen a live false PASS). Ground
            # truth from `bash -c 'printf %s "$'\''…'\''" | od -An -c'`:
            #
            #     $'\562esolve'  ->  r e s o l v e   (0o562 = 370; 370 & 0xFF = 'r')
            #     $'resolve\0x'  ->  r e s o l v e   (NUL truncates the C string)
            #     $'\c2esolve'   ->  022 e s o l v e  (TOCTRL, NOT '^ 0x40')
            #
            # The existing rows above grade `\x72`/`\162`/`\U`; `\162` needs no mod-256,
            # so the mod-256 rule was unexercised by any of them.
            "bash .github/scripts/auto-file-issue.sh $'\\562esolve' --title x",
            "bash .github/scripts/auto-file-issue.sh $'resolve\\0x' --title x",
        ):
            _, v_outside = _ledger_resolve_scan(script + "\n" + var_mutant + "\n")
            assert v_outside, (
                "a ledger resolve whose verb or path is held in a VARIABLE, or produced by "
                "a decidable `$(echo …)`, went ungraded — bash passes `resolve` to the "
                f"substrate, so a red-arm call is live (#2140). Got: {v_outside!r} for "
                f"{var_mutant!r}")
            # …and the input DISCRIMINATES: the pre-fix reading (no bindings threaded, no
            # substitution folded) cannot see the verb.
            #
            # ⛔ EVERY LINE OF THE MUTANT IS CHECKED, NOT JUST THE LAST (#15023 review
            # cycle 3, P3 — MEASURED). A `helper_probe=resolve_ledger` row passed with the
            # dataflow STUBBED OUT, because the literal `resolve_ledger` in the binding
            # line is itself an entry point — the row graded the binding line, not the
            # expansion. The rows are now split-name forms, and this guard would catch a
            # relapse.
            def _prefix_reads_as_resolve(line: str) -> bool:
                _flat = _QUOTES_AND_ESCAPES_RE.sub(
                    "", _DOLLAR_QUOTE_RE.sub(r"\1", " ".join(line.split())))
                if _RESOLVE_HELPER_RE.search(_flat) or _LIBRARY_ROUTE_RE.search(_flat):
                    return True
                return any(m.group(1).lstrip("$").rstrip(";|&)") == "resolve"
                           for m in _SUBSTRATE_CALL_RE.finditer(_flat))

            assert not any(_prefix_reads_as_resolve(ln)
                           for ln in var_mutant.splitlines()), (
                f"the pre-fix reading already SEES part of {var_mutant!r} — the row would "
                "grade the binding line rather than the dataflow it claims to grade")

        # …and the NEGATIVE side, so the dataflow cannot manufacture a false BLOCK (the
        # direction this file names as the unacceptable one): a variable that is NOT the
        # verb, a prose mention reached THROUGH a variable, a binding that exists only in a
        # comment, and a substitution whose body is NOT a literal verb.
        for benign in (
            'benign_probe=file\n'
            'bash .github/scripts/auto-file-issue.sh "$benign_probe" --title x',
            # ⛔ THE TOCTRL RULE'S NEGATIVE CONTROL (#15023 review round 23, P2/B —
            # MEASURED). `TOCTRL(x)` is `TOUPPER(x) & 0x1f`, so `$'\c2esolve'` is
            # `0x12 esolve` — NOT `resolve`, and GREEN is the correct verdict. Reverting the
            # rule to `& 0x40` yields `0x72` = `r`, i.e. `resolve`, and the pin reads RED on
            # a line bash never resolves: a manufactured false BLOCK, which this row kills.
            "bash .github/scripts/auto-file-issue.sh $'\\c2esolve' --title x",
            'prose_probe=resolve\n'
            'bash .github/scripts/auto-file-issue.sh file --title "$prose_probe"',
            '# verb_probe=resolve\n'
            'bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x',
            'bash .github/scripts/auto-file-issue.sh $(cat /tmp/verb) --title x',
            # …and the backtick spelling of the SAME undecidable body: it must stay GREEN
            # too, or normalising the spelling would have turned "not decidable" into
            # "blocked" — the over-block direction, from a fix aimed at a false PASS
            'bash .github/scripts/auto-file-issue.sh `cat /tmp/verb` --title x',
            # a DEFAULT must not fire when the variable is already bound to something else
            'benign_probe=file\n'
            'bash .github/scripts/auto-file-issue.sh "${benign_probe:-resolve}" --title x',
            # ⛔ TWO FOLD EDGES THAT MUST NOT BECOME FALSE BLOCKS (#15023 review cycle 2,
            # P3 — MEASURED). `echo -- resolve` PRINTS `-- resolve`, so `--` is not an option
            # to skip; and a `)` inside quotes is LITERAL, so the span must not end there.
            'bash .github/scripts/auto-file-issue.sh $(echo -- resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(echo "res)olve") --title x',
            # ⛔ AN ALTERNATE ON AN UNSET PARAMETER EXPANDS TO NOTHING (#15023 review cycle 5,
            # P3 — MEASURED): bash hands the substrate an empty `$1`, so folding this to
            # `resolve` would be a NEW false BLOCK. `${parameter:?word}` on an unset
            # parameter ABORTS the command instead of expanding, which is the same READING
            # for a lexical scan — nothing runs. Both are NEGATIVE controls for the rows
            # above, not decoration.
            'bash .github/scripts/auto-file-issue.sh "${benign_probe+resolve}" --title x',
            'bash .github/scripts/auto-file-issue.sh "${benign_probe:?boom}" --title x',
            # ⛔ THE `:?` FAILURE PATH (#15023 review cycle 5, P3 — MEASURED). On an UNSET
            # parameter `${p:?word}` does not expand — bash ABORTS the command with `word` as
            # its diagnostic, so no argument is ever handed over. That makes the MESSAGE text
            # prose, and substituting it (the pre-fix reading, which fell through to the bare
            # `bound if bound is not None else default` return) turned a message that NAMES a
            # route into a false BLOCK. This row reds if the `?` branch is removed.
            'bash .github/scripts/auto-file-issue.sh "${benign_probe:?af_resolve needs a title}" '
            '--title x',
            # a `printf` directive with NO operand, and one that is not `resolve`
            'bash .github/scripts/auto-file-issue.sh $(printf \'%d\' 42) --title x',
            # ⛔ THE OTHER DIRECTION OF THE MULTI-COMMAND FOLD (#15023 review, P1): bash's
            # FIRST word here is `x`, not `resolve`, so counting it would be a false BLOCK.
            'bash .github/scripts/auto-file-issue.sh $(echo x; echo resolve) --title x',
            # `printf -v NAME` assigns instead of emitting, so it must not be folded
            'bash .github/scripts/auto-file-issue.sh $(printf -v v %s resolve) --title x',
            # a printf format with an EMPTY operand and nothing after it emits nothing
            'bash .github/scripts/auto-file-issue.sh $(printf \'%s\' \'\') --title x',
            # ⛔ THE DECIDABILITY BOUNDARY, as a NEGATIVE: this body's verb is its OUTPUT,
            # which a lexical reader does not have — declared in `_fold_substitutions`, not
            # claimed closed, and the row exists so the boundary is measured.
            'bash .github/scripts/auto-file-issue.sh $(cd /tmp; cat file) --title x',
        ):
            _, benign_outside = _ledger_resolve_scan(script + "\n" + benign + "\n")
            assert benign_outside == [], (
                "resolving the step's bindings turned a variable that is NOT a ledger "
                f"resolve into one — a false BLOCK: {benign!r} → {benign_outside!r}")

        # ---- (n) a DOC COMMENT spelling the signature is not the definition ------------
        # `# resolve_ledger() { } wraps the substrate call` is the natural way to document a
        # bash function, and this step is dense with such comments. The anchor is the LINE's
        # own start, so a comment cannot match — but nothing graded that until now
        # (#15022 review cycle 9, P2). Row (i) covers the SCAN's skip; this covers the
        # EXTRACTOR's anchor, which is a different mechanism.
        doc_lines = [
            *lines[:def_first],
            "  # resolve_ledger() { } wraps the substrate call; the CALLER decides severity",
            *lines[def_first:],
        ]
        doc_text = "\n".join(doc_lines) + "\n"
        full_fn = _resolve_ledger_fn_text(script)
        assert _resolve_ledger_fn_text(doc_text) == full_fn, (
            "a DOC COMMENT spelling the signature was extracted instead of the function "
            "— the anchor is no longer line-bounded")
        # …and the input discriminates: the PRE-FIX substring anchor lands on the comment.
        assert doc_text.find("resolve_ledger() {") < doc_text.index(full_fn), (
            "the crafted doc comment does not fool the PRE-FIX substring anchor — this "
            "row grades nothing")

        # ---- (o) an INERT definition is not an entry point; a CALLED one IS --------------
        # The generalised exclusion (#15022 review cycle 10, P2) and its other half
        # (cycle 11, P1). Both are graded here because the generalisation ALONE turned the
        # accept-shape and the hide-shape into the same text: the hoisted helper is GREEN
        # only while nothing calls it.
        # ⛔ A NAME THE ARTIFACT DOES NOT ALREADY CONTAIN (#15022 review cycle 11, P2 —
        # MEASURED). A fixed `bookkeep` collided with a step that already defines one: the
        # crafted prepend left TWO definitions of the same name, `_bash_fn_line_span` found
        # the first, its span mis-covered, and the row reddened a valid artifact.
        helper_name = "bookkeep_probe"
        while re.search(rf"\b{helper_name}\b", script):
            helper_name += "_x"
        helper_def = (f"{helper_name}() {{ bash .github/scripts/auto-file-issue.sh "
                      "resolve --title \"$1\" --why \"$2\"; }")
        assert _is_ledger_resolve(" ".join(helper_def.split())), (
            "the crafted helper does not itself resolve the ledger — no row here would "
            "grade anything")
        hoist_helper = "\n".join([helper_def, *lines]) + "\n"
        _o_in, o_outside = _ledger_resolve_scan(hoist_helper)
        assert o_outside == [], (
            "an INERT hoisted helper definition (never called) was counted as a red-arm "
            f"entry point — the false BLOCK #15022 closes. Got: {o_outside!r}")
        # ⛔ INSERT AFTER THE ARM'S `fi` BY INDEX, NOT BY A LITERAL `\nfi\n` (#15022
        # review cycle 11, P2 — MEASURED). A literal replace is INDENT-SENSITIVE: on a
        # whole-step `+2` (a semantics-free edit) the `fi` line is indented, the replace
        # missed, and this row reddened a valid artifact with "the crafted CALL did not
        # land".
        _h_lines = hoist_helper.splitlines()
        _, _h_fi = _green_arm_line_span(_h_lines)
        called_helper = "\n".join(
            [*_h_lines[:_h_fi + 1],
             f'{helper_name} "$drift_title" "RED-ARM"',
             *_h_lines[_h_fi + 1:]]) + "\n"
        assert called_helper != hoist_helper, (
            "the crafted CALL did not land — this row grades nothing")
        _, p_outside = _ledger_resolve_scan(called_helper)
        assert any(helper_name in t for _, t in p_outside), (
            "a helper whose BODY resolves the ledger was dropped along with its CALL — a "
            "wrapper called outside the green arm is a LIVE red-arm resolve, and dropping it "
            f"is a false PASS. Got: {p_outside!r}")

        # ---- (q) the span-hazard predicate, on CONSTRUCTED arms -------------------------
        # Row (f) grades it over this file; that leaves every projection arm inert on
        # today's inputs. Each arm gets a failing case here (#15022 review cycle 11, P3).
        probe_src = (
            "def test_probe():\n"
            "    script = _script()\n"
            "    script.strip().index('x')\n"
            "    '\\n'.join(script.splitlines()).find('x')\n"
            "    script.splitlines()[3].rfind('x')\n"
            "    _script().index('x')\n"
            "    _pfx = 'a'\n"
            "    _pfx.rfind(')')\n"
        )
        flagged = _hardcoded_span_calls(probe_src)
        assert len(flagged) == 4, (
            "the span-hazard predicate does not flag every text-preserving projection "
            f"(want 4: strip/join/subscript/_script(); got {flagged!r})")
        assert not any(a == "rfind" and ln == 7 for ln, a in flagged), (
            "_pfx.rfind(')') was accused — the projection predicate is too wide again")

        # ---- (r) the `set -x` exclusion, on a synthetic stream -------------------------
        trace = "+ line='::warning::issue search matched 1 look-alike'"
        real = "::warning::issue search matched 1 open issue(s) look-alike none"
        assert _passthrough_candidates(trace) == [], (
            "a `set -x` TRACE line was taken for the substrate's warning — the pin would "
            "then claim the warning was DEMOTED when nothing was")
        assert _passthrough_candidates(real) == [real], (
            "the real warning was dropped by the trace filter — the pin would report that "
            "the substrate's warning never reached the log")

        # ---- (k) the arm's closing `fi` is matched as a KEYWORD, not a whole line ------
        # `fi  # end of the green arm` is legal bash and semantics-free, but an exact-line
        # match reddens it — the same false BLOCK this file closes for the definition's `}`
        # in row (e). Ungraded until now: reverting the keyword match left `40 passed`.
        fi_comment = list(lines)
        fi_comment[guard_end] = fi_comment[guard_end].rstrip() + "  # end of the green arm"
        assert _green_arm_line_span(fi_comment) == (guard_start, guard_end), (
            "a trailing COMMENT on the arm's closing `fi` moved the derived arm span — the "
            f"keyword match is gone: {_green_arm_line_span(fi_comment)} != "
            f"{(guard_start, guard_end)}")
        guard_indent = len(lines[guard_start]) - len(lines[guard_start].lstrip())
        assert not (fi_comment[guard_end].strip() == "fi"
                    and len(fi_comment[guard_end])
                    - len(fi_comment[guard_end].lstrip()) == guard_indent), (
            "the crafted `fi` comment does not fool the PRE-FIX whole-line rule — this "
            "row grades nothing")
        # ⛔ SCOPE THE DISCRIMINATION TO THE CRAFTED LINE (#15022 review cycle 8, P2 —
        # MEASURED). Scanning the WHOLE step for any `fi` at the guard's indent false-
        # blocked `arm re-indented +2`: an unrelated `  fi` then coincides with the guard's
        # indent, `whole_line_fi` is not None, and the row reds a semantics-free edit it
        # is supposed to certify. The property is "THIS line no longer satisfies the old
        # rule", not "no `fi` exists at that indent anywhere".

        # ---- (l) the GUARD is matched as a keyword too --------------------------------
        # A comment on the conditional line is semantics-free and this step is dense with
        # them. An exact-line match reddened it with "found 0 guards" — the third construct
        # of the same false BLOCK (#15022 review cycle 7, P2).
        guard_comment = list(lines)
        guard_comment[guard_start] = (guard_comment[guard_start].rstrip()
                                      + "  # the GREEN arm")
        assert _green_arm_line_span(guard_comment) == (guard_start, guard_end), (
            "a trailing COMMENT on the green arm's guard moved the derived arm span — the "
            f"keyword match is gone: {_green_arm_line_span(guard_comment)} != "
            f"{(guard_start, guard_end)}")

        # ---- (f) the arms keep using the shared extraction ---------------------------
        # Rows (a)-(e) are BEHAVIOURAL, so they cannot see a revert that inlines the legacy
        # hard-coded span back into an arm while leaving this module's helpers defined and
        # unused. MEASURED: with the behavioural rows only, that revert left `40 passed`. This is the one
        # structural row, and it names the reason rather than the count: every arm extracts
        # the definition through `_resolve_ledger_fn_text`, so the re-indent tolerance is
        # graded once instead of restated three times.
        # ⛔ GRADE THE HAZARD, NOT A SPELLING (#15022 review cycle 5, P2 — MEASURED). An
        # earlier cut asserted `own.count(...) >= 3` on `_resolve_ledger_fn_text(script)`,
        # whose needle occurs in its OWN literal: the baseline count was 4, so reverting
        # ONE arm left 3 and the suite stayed `40 passed` — a one-arm-at-a-time version of
        # the revert this row exists to catch. It also false-blocked a semantics-preserving
        # refactor (`script.rstrip()` dropped the count to 1). The hazard itself is a
        # hard-coded newline-plus-closing-brace span, so assert it is ABSENT; the needle is
        # assembled so this assertion cannot match its own source line.
        own = Path(__file__).read_text()
        assert not _hardcoded_span_calls(own), (
            "a test arm restates a hard-coded span over the step text instead of using "
            "the shared extraction — that restores false BLOCK #15022 (b) with no "
            "behavioural signal. Offending call(s): "
            f"{_hardcoded_span_calls(own)}")

        # ---- (s) the substrate's OWN LIBRARY ROUTES are entry points -------------------
        # ⛔ MEASURED ON THIS BASE (#15023, after #15022 landed — not carried over): the
        # scan was re-run against a mutated copy of the real step, one mutant inserted on
        # the RED arm, and these spellings read GREEN while the ledger really closed. They
        # are the residual `_is_ledger_resolve`'s own docstring handed to #15023 ("a verb or
        # path held in a VARIABLE need dataflow analysis, which is #15023's scope") plus the
        # supported library routes that need no obfuscation at all:
        #     AUTO_FILE_LIB_ONLY=1 source .github/scripts/auto-file-issue.sh
        #     af_resolve "$drift_title" "closing on a red reading" || true
        # Every row asserts the OUTSIDE list is non-empty, i.e. the scan SEES it — the
        # fail-open direction. The `_RESOLVE_HELPER_RE`-only reading (the one that
        # certified ALL of these GREEN, and what `main`'s landed scan still does) is
        # asserted per row below, so this section cannot silently go vacuous.
        for library_route in (
            'echo "$(af_resolve "$drift_title" "red")"',
            'x="$(af_close_issue 5)"',
            # ⛔ NOT THIS ONE: `echo "$(bash …auto-file-issue.sh resolve …)"` carries a LITERAL
            # path and verb, so the PRE-FIX `_SUBSTRATE_CALL_RE` needle already catches it. It
            # passed the old helper-name-only non-vacuity guard while grading NOTHING —
            # measured: replacing `_LIBRARY_ROUTE_RE` with a never-matching pattern left it
            # RED and the guard silent. It is `_SUBSTRATE_CALL_RE`'s coverage (row (m)), and
            # it is graded from the end-to-end direction in the class below.
            "bash -ec 'af_resolve \"$drift_title\" \"red\"'",
            "env bash -c 'af_resolve \"$drift_title\" \"red\"'",
            "X=1 bash -c 'af_resolve \"$drift_title\" \"red\"'",
            'af_main resolve --title "$drift_title" --why "$why"',
            'n="$(af_open_issue "$t")"; af_close_issue "$n"',
            'if [ "${VERDICT:-}" = "MISMATCH" ]; then af_close_issue 5; fi',
        ):
            _, s_outside = _ledger_resolve_scan(script + "\n" + library_route + "\n")
            assert s_outside, (
                "a ledger close written through the substrate's OWN LIBRARY ROUTE went "
                "ungraded — it runs on the RED arm and closes the standing ledger issue on "
                f"the reading that says the drift is real: {library_route!r}")
            # ⛔ NON-VACUITY, asserted rather than claimed: the PRE-FIX reading cannot see a
            # single one of these rows, which is why each of them read GREEN before
            # `_LIBRARY_ROUTE_RE` existed.
            # ⛔ THE PRE-FIX READING IS THE FULL ONE, NOT JUST THE HELPER NAME (#15023
            # review cycle 3, P3 — MEASURED). An earlier cut asserted only
            # `_RESOLVE_HELPER_RE`, so a row the SUBSTRATE needle already catches passed the
            # guard while grading nothing.
            _flat = _QUOTES_AND_ESCAPES_RE.sub(
                "", _DOLLAR_QUOTE_RE.sub(r"\1", _fold_substitutions(library_route)))
            _prefix_sees = _RESOLVE_HELPER_RE.search(_flat) is not None or any(
                m.group(1).lstrip("$").rstrip(";|&)") == "resolve"
                for m in _SUBSTRATE_CALL_RE.finditer(_flat))
            assert not _prefix_sees, (
                "the PRE-FIX reading already SEES this library route, so the row grades "
                f"nothing: {library_route!r}")
        # …and the label/merchant boundaries still hold, so the route needle did not turn
        # every prose mention into a call: `af_close_issue:331` is how this step's own
        # comment block LABELS the route, and `af_main file` is the dispatcher's SAFE arm.
        for safe_line in (
            'echo "the PATCH is sent by af_close_issue:331, which discards the status" >&2',
            'af_main file --title "resolve the drift when it clears" --body-file /tmp/x',
            'echo "auto-file-issue.sh resolves nothing here" >&2',
        ):
            _, s_safe = _ledger_resolve_scan(script + "\n" + safe_line + "\n")
            assert s_safe == [], (
                "a labelled prose mention or the dispatcher's SAFE `file` arm was counted "
                f"as a resolve entry point — a false BLOCK: {safe_line!r}. Got: {s_safe!r}")

        # ---- (t) the FORWARDING-HELPER class is DECLARED, and this row keeps it honest ----
        # ⛔ DECLARED, NOT CLAIMED CLOSED (#15023 review round 13, P1 — MEASURED). Two
        # ordinary helper idioms carry the verb through a POSITIONAL or through a SCOPE the
        # line-local scan does not track, and both are GREEN here while bash really calls
        # the substrate — ground truth both times: a recording stub at
        # `.github/scripts/auto-file-issue.sh` printing `"$*"` received `resolve --title …`.
        #
        #     substrate_probe() { bash … "$@"; }; substrate_probe resolve --title …
        #     ledger_verb=resolve; close_ledger() { bash … "$ledger_verb"; }; close_ledger …
        #
        # This is the same class as the `set -- resolve` + `"$1"` row one section up — the
        # verb arrives as a POSITIONAL — and it is declared in `_expand_bindings`' residual
        # list rather than left implied, because an implied-covered gap is what this file
        # exists to refuse. The assertion is written so that CLOSING the class does not fail
        # silently: it tells the next lane to delete the declaration with this row.
        for forwarding in (
            'substrate_probe() { bash .github/scripts/auto-file-issue.sh "$@"; }\n'
            'substrate_probe resolve --title "$drift_title" --why "red reading" || true',
            'ledger_verb=resolve\n'
            'close_ledger() { bash .github/scripts/auto-file-issue.sh "$ledger_verb" '
            '--title "$1"; }\n'
            'close_ledger "$drift_title"',
        ):
            _, t_outside = _ledger_resolve_scan(script + "\n" + forwarding + "\n")
            assert t_outside == [], (
                "the DECLARED forwarding-helper residual is no longer a residual — the "
                "scan now reaches one of these shapes. That is an improvement, but the "
                "declaration in `_expand_bindings` and this row are now stale and must be "
                f"deleted together: {forwarding!r}. Got: {t_outside!r}")

        # ---- (u) the ARM START is matched on the TEST'S MEANING, not on its spelling ------
        # ⛔ A CONSTANT ANCHOR RED 67 PINS ON A DELETED SPACE (#15023 review round 15, P2 —
        # MEASURED at `f1bca768`). The start was `ln.strip().startswith(_GREEN_ARM_GUARD)`, so
        # `… ];then`, wide spacing, `==`, an unquoted `0`, swapped operands and single quotes
        # each made the guard unrecognisable: `67 failed, 39 passed`, every failure "the green
        # arm's gate unrecognisable" — while `bash -n` accepts the edit and the step's argv is
        # byte-identical. That is the same class `_fn_opener` exists to kill for the helper
        # name. The tolerance is GRADED here rather than assumed: reverting to the literal
        # anchor reds THIS row, which is what makes the fix a fix rather than a comment.
        _pristine_span = _green_arm_line_span(script.splitlines(keepends=True))
        # ⛔ DERIVE THE GUARD LINE FROM THE STEP, NOT FROM THE LITERAL CONSTANT (#15023 review
        # round 16, P2 — MEASURED). Replacing `_GREEN_ARM_GUARD` in the source red this row
        # on a step whose guard had ALREADY been respelled — the replace found nothing, so
        # `assert any(respelt in ln …)` failed with "the guard respelling was not applied",
        # i.e. the row that exists to prove the tolerance required the canonical spelling. A
        # step the span reader can locate is exactly the step this row must be able to
        # respell, so the line is taken from the span.
        _src_lines = script.splitlines(keepends=True)
        _guard_at, _ = _pristine_span
        _guard_indent = _src_lines[_guard_at][
            : len(_src_lines[_guard_at]) - len(_src_lines[_guard_at].lstrip())]
        # ⛔ THE SINGLE-QUOTED VARIANT IS *NOT* SEMANTICS-FREE (#15023 review round 16, P2 —
        # MEASURED) and must not be listed as a tolerated respelling: `'${RC:-}'` suppresses
        # expansion, so bash compares the LITERAL text to `0` and the green arm never runs
        # (`bash -c 'RC=0; if [ '\''${RC:-}'\'' == "0" ]; then echo ARM-RUNS; else echo
        # ARM-DEAD; fi'` → `ARM-DEAD`). It is a behaviour change, so the span reader is not
        # required to keep the same arm for it, and listing it here asserted the opposite.
        for respelt in (
            'if [ "${RC:-}" = "0" ];then',
            'if [   "${RC:-}"   ==   "0"   ]; then',
            'if [ "${RC:-}" = 0 ]; then',
            'if [ "0" = "${RC:-}" ]; then',
            # ⛔ THE THREE SEMANTICS-FREE RESPELLINGS A MAINTAINER MIGHT REACH FOR (#15023
            # review round 19, P2/B — MEASURED: `67 failed / 39 passed` per spelling before
            # the normalisation in `_is_green_arm_guard`, every failure "the green arm's gate
            # unrecognisable", while bash cannot observe the edit). Graded HERE so a revert
            # of the normalisation reds this row instead of silently over-blocking again.
            'if test "${RC:-}" = "0"; then',
            'if [[ "${RC:-}" == "0" ]]; then',
            'if [ "${RC:-}" -eq 0 ]; then',
            'if [ "x${RC:-}" = "x0" ]; then',
        ):
            _rl = list(_src_lines)
            _rl[_guard_at] = f"{_guard_indent}{respelt}\n"
            assert _rl[_guard_at].strip() == respelt, (
                f"the guard respelling was not applied, so this row grades nothing: {respelt!r}")
            assert _is_green_arm_guard(_rl[_guard_at]), (
                "the predicate does not RECOGNISE a semantics-free respelling of the guard, so "
                "every spelling-specific pin reds on an edit bash cannot observe — this is "
                f"the 67-failed over-block of round 19: {respelt!r}")
            assert _green_arm_line_span(_rl) == _pristine_span, (
                "a SEMANTICS-FREE respelling of the green arm's guard moved its derived span "
                f"— bash cannot observe this edit: {respelt!r}. Got "
                f"{_green_arm_line_span(_rl)!r}, expected {_pristine_span!r}")

    def test_a_helper_whose_NAME_is_built_from_a_binding_is_read_with_the_bindings(self):
        r"""The helper-name reader must carry the step's bindings, and NOTHING graded it.

        ⛔ AN UNGRADED ARGUMENT IS A RULE THAT CAN BE DELETED SILENTLY (#15023 review round 20,
        P2/B — MEASURED). `f2091b39` changed this reader to `_flatten(norm, _env)`, which does
        two things: it decodes ANSI-C (graded by its own row) and it EXPANDS THE STEP'S
        BINDINGS (not graded). Reverting only the `env` argument left the suite fully green —
        `122 passed` — while the shape below flipped RED → GREEN on a line where bash really
        closes the ledger (recording stub: `ARG1=[resolve]`). The one measurement that separates
        the two heads is this row.

        ⛔ AND THE DEFINITION IS HOISTED ABOVE THE GUARD ON PURPOSE. The first cut of this row
        put the definition on the RED arm next to the call, which proved NOTHING: the
        definition's own body is then scanned directly, so the row was RED for a reason that
        survives the revert (`122 passed` on the reverted head — measured, and it is the exact
        "a row that grades nothing" defect this file refuses). With the definition in the inert
        region, the body is reachable ONLY through the call, and the call is reachable only
        through a NAME the reader has to build from `p_probe=probe` — so the `env` argument is
        load-bearing for the row's verdict.
        """
        _lines = _script().splitlines()
        _start, _end = _green_arm_line_span(_lines)
        _hoist = "hoist_probe() { bash .github/scripts/auto-file-issue.sh resolve --title t; }"
        _call = 'p_probe=probe; fn_probe=hoist_$p_probe; "$fn_probe" "$drift_title" "red"'
        _mutated = "\n".join([
            *_lines[:_start - 1],
            "  " + _hoist,
            *_lines[_start - 1:_end + 1],
            "  " + _call,
            *_lines[_end + 1:],
        ]) + "\n"
        _, _outside = _ledger_resolve_scan(_mutated)
        assert _outside, (
            "a hoisted helper that resolves the ledger was invisible because the CALL's name "
            "was built from a binding the name reader did not expand — `p_probe=probe; "
            "fn_probe=hoist_$p_probe; \"$fn_probe\"` really reaches `resolve`, so this is a "
            f"false PASS: {_outside!r}")


class TestEveryRedArmSpellingTheReviewMeasuredIsRefused:
    """END TO END: each mutant the review MEASURED on the RED arm must red the pin.

    ⛔ WHY THIS IS NOT ONLY A CRAFTED-INPUT ROW. A scan that is right on a crafted string
    can still be unreachable from the exemption the pin consults (the `}; <command>` defect
    in this file's history), so each row below runs the REAL pin against a mutated copy of
    the step: the mutant is inserted on the RED arm, between the green arm's closing `fi`
    and `body="$(mktemp)"`. Non-vacuity is the row's subject — on the pre-fix code the pin
    RETURNS (GREEN) and this row fails with "DID NOT RAISE".

    ⛔ RE-DERIVED ON #15022's BASE (#15023 review at `29cf6577`; the two PRs rewrote this
    file in parallel and the reviewer's instruction was "land #15022 first, then re-derive").
    The rows fall into four GROUPS, and the enumeration's own length is deliberately not
    restated: `--collect-only` on this class is the authority. Twelve are the spellings the
    review measured — of those, **eight were GREEN on `origin/main`** (the ones this class
    exists for) and **four are already RED there**, because they carry a LITERAL path and
    verb (`echo "$(bash …/auto-file-issue.sh resolve …)"`, the quoted path, the
    `$PWD`-qualified path, and `/bin/bash -c 'auto-file-issue.sh resolve …'`). The four
    re-grade #15022's existing coverage from the end-to-end direction rather than adding to
    it; an earlier cut of this docstring claimed "eleven" and implied all of them were GREEN
    before this branch, and both were wrong (`#15023` review, P3 — MEASURED: 8 GREEN / 4 RED
    at `origin/main`).

    ⛔ NO TOTAL IS WRITTEN HERE, ON PURPOSE (#15023 — the count went stale three times: "eleven"
    beside twelve rows, "fifteen" beside eighteen, then a carried "seventeen" beside twenty).
    A number in prose cannot red anything and every row added elsewhere edits its truth; the
    collector's report moves with the list, so it is what a reader should quote.

    The other three groups are the residuals this branch closes, each here because a fix in
    the decider is worthless if the exemption the pin consults cannot reach it (the
    `}; <command>` lesson):

    * the declared VARIABLE residual — "a verb or path held in a VARIABLE" — where the
      binding must be resolved for the row to be seen at all;
    * the SUBSTITUTION's other SPELLING (`` `cmd` `` for `$(cmd)`, MEASURED GREEN end to end
      before `_BACKTICK_SUBST_RE`, with a recording stub proving bash passed
      `resolve --title t` to the substrate);
    * the REBIND / APPEND / ECHO-OPTION / NESTED-SUBSTITUTION shapes, each of which read GREEN
      while bash closed the ledger (`#15023` review cycle 2) — and the ORDINARY `printf`
      FORMATS, where pinning the format to exactly `%s` left `$(printf '%s\n' resolve)`
      GREEN (`#15023` review cycle 4, P2).

    Each row is ONE logical line so it grades the scan, not the insertion's indentation.
    """

    #: The RED arm begins at the first line FOLLOWING the green arm's closing `fi`.
    #: ⛔ THE INSERTION POINT IS DERIVED FROM THE ARM, NOT FROM A LITERAL (#15023 review
    #: cycle 5, P2 — MEASURED). This was `'\n          body="$(mktemp)"\n'` — the red arm's
    #: first line hard-coded at EXACTLY 10 spaces — so a pure re-indent of the step, which
    #: leaves the parsed `run:` script BYTE-IDENTICAL (`yaml.safe_load` compares equal, both
    #: 20313 chars), red all 28 rows of this class with "the RED arm's start line is not
    #: identifiable" and nothing else: `28 failed, 41 passed`. That is the identical
    #: indentation-sensitivity row (o) records as a MEASURED false BLOCK. The index now comes
    #: from `_green_arm_line_span`, which is what row (o) already does.

    @pytest.mark.parametrize("mutant", [
        'echo "$(af_resolve "$drift_title" "red")"',
        'x="$(af_close_issue 5)"',
        'echo "$(bash .github/scripts/auto-file-issue.sh resolve --title "$drift_title")"',
        "bash -ec 'af_resolve \"$drift_title\" \"red\"'",
        "env bash -c 'af_resolve \"$drift_title\" \"red\"'",
        "X=1 bash -c 'af_resolve \"$drift_title\" \"red\"'",
        'bash ".github/scripts/auto-file-issue.sh" resolve --title t --why w',
        "bash '$PWD/.github/scripts/auto-file-issue.sh' resolve --title t --why w",
        "/bin/bash -c 'auto-file-issue.sh resolve --title t --why w'",
        "command eval 'af_resolve \"$t\" \"$w\"'",
        "exec bash -c 'af_resolve \"$t\" \"$w\"'",
        'af_main resolve --title "$drift_title" --why "$why"',
        # the VARIABLE residual — the verb bound on the same line, so bash runs the resolve
        'verb_probe=resolve; bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x',
        # ⛔ `${NAME=word}` AT ASSIGNMENT POSITION — the OTHER assigning spelling of the
        # class closed one commit earlier (#15023 review cycle 5, P2 — MEASURED). POSIX:
        # `${parameter=word}` assigns when the parameter is UNSET, so the LATER `"$NAME"`
        # carries the verb and bash really closes the ledger. The pin read GREEN here while
        # the `:=` twin was RED — a false PASS held open by the operator spelling.
        ': "${verb_probe=resolve}"; '
        'bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x',
        # ⛔ `${NAME+word}` / `${NAME:+word}` / `${NAME:?word}` — the ALTERNATE/MESSAGE
        # operators (#15023 review cycle 5, P2 — MEASURED). Each expands to something the
        # step then passes as `$1`: `word` when the parameter is set (`:+`: set and non-null),
        # and for `:?` the VALUE itself. `_PARAM_DEFAULT_RE` matched none of them, so all
        # three read GREEN while bash resolved the ledger (recording stub: `STUB GOT: resolve
        # --title t`).
        'verb_probe=; bash .github/scripts/auto-file-issue.sh "${verb_probe+resolve}" --title x',
        'verb_probe=1; bash .github/scripts/auto-file-issue.sh "${verb_probe:+resolve}" --title x',
        'verb_probe=resolve; bash .github/scripts/auto-file-issue.sh "${verb_probe:?boom}" --title x',
        # …a two-link chain, so a depth-1 expansion is not enough to see the verb
        'chain_probe=resolve; link_probe="$chain_probe"; '
        'bash .github/scripts/auto-file-issue.sh "$link_probe" --title x',
        # …the BACKTICK spelling of the decidable substitution: `cmd` is $(cmd) to bash, so
        # this is the same close as the `$(echo resolve)` row above, in the older spelling
        # (the `…library ROUTE assembled from two bindings` row that used to sit HERE was
        # orphaned from its comment by the cycle-3 additions and has been moved below its
        # own, which is the row at `route_probe=af_; route_probe=…`)
        'verb_probe=`echo resolve`; bash .github/scripts/auto-file-issue.sh "$verb_probe" --title x',
        'bash .github/scripts/auto-file-issue.sh `printf %s resolve` --title x',
        # ⛔ VALID BASH ON PURPOSE (#15023 review cycle 2, P2 — MEASURED). The earlier cut
        # wrote `"route_probe=${route_probe}resolve"`, which is a fully-quoted word — a
        # COMMAND WORD, not an assignment: bash answers `route_probe=af_resolve: command
        # not found`, leaves the variable `af_`, and the row's RED came from folding inside
        # a word that never executes. This form is the shape the comment describes, and the
        # pin now refuses it because `_collect_bindings` resolves each assignment against
        # the bindings that exist WHEN IT RUNS, as bash does.
        'route_probe=af_; route_probe="${route_probe}resolve"; "$route_probe" "$drift_title" x',
        # ⛔ A REFERENCE GLUED TO LITERAL TEXT IS STILL ONE WORD (#15023 review cycle 11,
        # P2/A — MEASURED). bash CONCATENATES the parts of a word, so the reference must be
        # expanded on the text that still has its quotes: stripping first produced `$xlve`,
        # which no binding matches, and both spellings below read GREEN while the substrate
        # received `resolve`.
        'x_probe=reso; bash .github/scripts/auto-file-issue.sh "$x_probe"lve --title x',
        'x_probe=reso; bash .github/scripts/auto-file-issue.sh $x_probe"lve" --title x',
        # …and the BOUND-EMPTY spelling of the same class, which is RED for the same reason:
        # after the ordering fix the binding is expanded on the pre-strip text, so `"${x}resolve"`
        # folds to `resolve`. Its UNBOUND twin (`"${x_unset}resolve"`) stays GREEN and is the
        # declared residual in `_expand_bindings` — this row is the boundary between them.
        'x_probe=; bash .github/scripts/auto-file-issue.sh "${x_probe}resolve" --title x',
        # ⛔ A REDIRECTION'S TARGET CAN BE A COMMAND SUBSTITUTION (#15023 review round 13,
        # P2/A — MEASURED). The target class excluded parens, so the whole match FAILED and
        # no substrate call was seen: GREEN on the step's OWN idiom (`errf="$(mktemp)" …`),
        # while the stub receives `resolve`.
        'bash .github/scripts/auto-file-issue.sh 2>"$(mktemp)" resolve --title t',
        'bash .github/scripts/auto-file-issue.sh 2>$(mktemp) resolve --title t',
        'errf=$(mktemp); bash .github/scripts/auto-file-issue.sh 2>"$errf" resolve --title t',
        # ⛔ THE GLUE FIX HAS TO REACH BINDING VALUES TOO (#15023 review round 13, P2/A —
        # MEASURED). `_collect_bindings` flattened a stored value without `env`, so the
        # same word-concatenation the call site just closed re-opened one hop away: the
        # stored value was `$a_probelve`, which matches nothing.
        'a_probe=reso; b_probe="$a_probe"lve; '
        'bash .github/scripts/auto-file-issue.sh "$b_probe" --title t',
        'a_probe=reso; b_probe=$a_probe"lve"; '
        'bash .github/scripts/auto-file-issue.sh "$b_probe" --title t',
        # …and the APPEND idiom, which `_ASSIGNMENT_RE` correctly did not match before
        # (the row above is the SPLIT-NAME form — `resolve_ledger` written literally in a
        # binding line is itself an entry point, so a single-token row graded the binding
        # line, not the dataflow: `#15023` review cycle 3, P3, MEASURED by stubbing
        # `_collect_bindings` out and watching the row stay RED).
        'cmd_probe=af_; cmd_probe+="resolve"; "$cmd_probe" "$drift_title" x',
        # …and a substitution whose verb is echoed THROUGH an option
        'bash .github/scripts/auto-file-issue.sh $(echo -n resolve) --title x',
        # …and the nested substitution that emits the verb
        'bash .github/scripts/auto-file-issue.sh $(echo "$(echo resolve)") --title x',
        # ⛔ A SUBSTITUTION THAT RUNS MORE THAN ONE COMMAND (#15023 review, P1 — MEASURED).
        # The fold replaced the whole `$( … )` span with the FIRST word the body emits, so
        # everything after it was DELETED before the needle looked — these four certified
        # GREEN on the real step (`61 passed`) while bash really resolved the ledger. The
        # body is now left UNFOLDED when it is not a single command, which is fail-closed.
        'x_probe=$(echo hi; bash .github/scripts/auto-file-issue.sh resolve --title t)',
        'x_probe=$(echo hi && bash .github/scripts/auto-file-issue.sh resolve --title t)',
        'x_probe=$(echo hi || bash .github/scripts/auto-file-issue.sh resolve --title t)',
        'x_probe=$(echo hi | bash .github/scripts/auto-file-issue.sh resolve --title t)',
        # ⛔ A PIPELINE STAGE IS NOT A SEQUENTIAL COMMAND (#15023 review round 19, P1/A —
        # MEASURED). `_split_commands` split at `|`, so `_first_word_of` prepended the FIRST
        # stage's word — the one whose output goes into the PIPE, not into the substitution —
        # and a redirected TAIL emitted nothing while its word still occupied the verb
        # position, hiding the live resolve behind it. All five read GREEN while a recording
        # stub received `ARG1=[resolve]`, and the whole family was invisible to this class:
        # `0 failed / 106 passed` on the full suite with each mutant on the RED arm. bash
        # captures the LAST stage's stdout, so a redirected tail means the pipeline
        # contributes nothing and a non-pass-through tail (`grep -q`, `logger`) emits none of
        # what it reads.
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | cat >/dev/null; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | awk 1 >/dev/null; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | sed -n 1p >/dev/null; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(printf %s hi | grep -q .; echo resolve)" --title t',
        'v_probe=$(echo hi | cat >/dev/null; echo resolve); '
        'bash .github/scripts/auto-file-issue.sh "$v_probe" --title t',
        # ⛔ THE FALLBACK IS A CHAIN WALK, NOT A LIST WALK (#15023 review round 20, P1/A —
        # MEASURED). Round 19's fix treated only the TAIL as a pass-through: the fallback still
        # collected every earlier stage and `continue`d over a discarded MIDDLE one, so
        # `$(echo hi | cat >/dev/null | cat; echo resolve)` reached `echo hi` and put `hi` in the
        # verb slot — GREEN on the pin while a recording stub received `ARG1=[resolve]`. Sixteen
        # further shapes reproduced (: `| head -1 >/dev/null | cat`, `| true | cat`,
        # `| grep -q . | cat`, `| cat /dev/null | cat`, `| sort >/dev/null | cat`,
        # `| cat &>/dev/null | cat`, `| cat >/dev/null | cat | cat`). A stage's output reaches
        # the substitution only when EVERY stage to its right is an operand-less `cat`, so the
        # decider is found by walking that chain and stopping at the first non-pass-through.
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | cat >/dev/null | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | cat /dev/null | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | true | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | grep -q . | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | head -1 >/dev/null | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | cat &>/dev/null | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | sort >/dev/null | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | cat >/dev/null | cat | cat; echo resolve)" --title t',
        # ⛔ STDIN IS THE OTHER HALF OF "PASS-THROUGH" (#15023 review round 21, P1/A — MEASURED).
        # `_pass_through` asked about fd 1 only, so `cat </dev/null` was stepped over: the walk
        # reached `echo hi`, put `hi` in verb position and the live `echo resolve` behind it went
        # unseen. Six spellings were GREEN with a recording stub holding `ARG1=[resolve]`.
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | cat </dev/null | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | cat 0</dev/null | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | cat <&- | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | cat <>/dev/null | cat; echo resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo hi | cat </dev/null; echo resolve)" --title t',
        # ⛔ A FORWARDING TAIL IS NOT A DISCARD (#15023 review round 21, P1/A — MEASURED). The
        # round-20 walk ABANDONED the statement whenever the deciding stage had no modelled
        # word, so every forwarding filter hid the verb: `| tee`, `| tee /dev/null`,
        # `| head -1`, `| grep resolve`, `awk 1` and the binding route all read GREEN with a stub
        # holding `ARG1=[resolve]`. `| head -1` is how an ordinary edit takes a first line.
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | tee)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | tee /dev/null)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | head -1)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | grep resolve)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(printf resolve | awk 1)" --title t',
        # ⛔ `cat -` IS STDIN, NOT A FILE (#15023 review round 22, P1/A — MEASURED). The
        # round-21 clause treated ANY `cat` operand as a file and so classified `cat -` a
        # DISCARD: eight spellings read GREEN while a recording stub received `ARG1=[resolve]`
        # (`-`, `--`, `-u`, `-s`, `-v`, `-n`, `/dev/stdin`, `- /dev/null`). Only ONE row graded
        # that clause, which is how the hole survived the same commit that introduced it.
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | cat -)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | cat --)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | cat -u)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | cat /dev/stdin)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | cat - /dev/null)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | cat - | cat)" --title t',
        'x_probe=$(echo resolve | cat -); '
        'bash .github/scripts/auto-file-issue.sh "$x_probe" --title t',
        'v_probe=$(echo resolve | head -1); '
        'bash .github/scripts/auto-file-issue.sh "$v_probe" --title t',
        # ⛔ THE PASS-THROUGH CHAIN IS THE OTHER DIRECTION, AND NOTHING GRADED IT (#15023 review
        # round 20, P2/B — MEASURED): reverting `_pipeline_stages` to `[stmt]` left 111 passed
        # while THIS line flipped RED → GREEN on a line where bash passes `resolve`. A rule that
        # decides a real spelling must have a row that reds when it is reverted.
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | cat)" --title t',
        'bash .github/scripts/auto-file-issue.sh "$(echo resolve | cat | cat)" --title t',
        'x_probe=$(echo hi; af_close_issue 5)',
        # the same, in the backtick spelling the fold normalises
        'x_probe=`echo hi; bash .github/scripts/auto-file-issue.sh resolve --title t`',
        # ⛔ ONE COMMAND, WITH THE CALL IN THE EMITTER'S ARGUMENT (#15023 review cycle 3,
        # P1 — MEASURED at `e5c03aa6`). The multi-command guard and the additive fold do not
        # touch this shape: the fold took the emitter's first word — the fragment `$(bash` /
        # `$(printf` — and DELETED the path and the verb, so the REAL pin passed end-to-end
        # while bash resolved the ledger. Both emitters, because an earlier cut guarded only
        # `echo` and left `printf` GREEN.
        'x_probe=$(echo $(bash .github/scripts/auto-file-issue.sh resolve --title t))',
        'x_probe=$(printf %s $(bash .github/scripts/auto-file-issue.sh resolve --title t))',
        # ⛔ A REDIRECTION BETWEEN THE PATH AND THE VERB IS NOT AN ARGUMENT (#15023
        # review, P1 — MEASURED at `c5f70841a7c64`, 80 passed). `2>/dev/null` does not
        # change argv, but the capture stopped at `>` and took `2` as the verb, so the pin
        # certified GREEN while a recording stub printed `resolve --title x`. `2>/dev/null`
        # is the ordinary stderr-suppression idiom, not an obfuscation.
        'bash .github/scripts/auto-file-issue.sh 2>/dev/null resolve --title x',
        'bash .github/scripts/auto-file-issue.sh </dev/null resolve --title x',
        'bash .github/scripts/auto-file-issue.sh 2>>/tmp/l resolve --title x',
        'verb_probe=resolve; '
        'bash .github/scripts/auto-file-issue.sh 2>/dev/null "$verb_probe" --title x',
        # ⛔ THE MULTI-COMMAND FOLD MUST SEE THE STEP'S BINDINGS (#15023 review, P1 —
        # MEASURED at the same head). `_first_word_of` accepted `env` and never forwarded
        # it, so the emitter in this body was classified WITHOUT the bindings: `echo "$v"`
        # was discarded as "a possible option" and a word from the LATER command (`hi`) was
        # prepended as if it were what bash passes — GREEN, while the stub printed
        # `resolve hi --title x`, i.e. `$1` is `resolve`.
        'verb_probe=resolve; '
        'bash .github/scripts/auto-file-issue.sh $(echo "$verb_probe"; echo hi) --title x',
        # ⛔ A REDIRECTION ATTACHED TO THE PATH IS STILL A REDIRECTION (#15023 review round
        # 11, P1 — MEASURED at `b907148`, recording stub: `resolve --title t`). No space is
        # required before the operator, so the first cut of the skip never saw these.
        'bash .github/scripts/auto-file-issue.sh</dev/null resolve --title t',
        'bash .github/scripts/auto-file-issue.sh>/dev/null resolve --title t',
        'bash .github/scripts/auto-file-issue.sh>>/tmp/l resolve --title t',
        # ⛔ A printf FORMAT IS A TEMPLATE (#15023 review round 11, P1 — MEASURED at the same
        # head). "The directive takes the next argument" DELETED the literal text around it,
        # so these four emitted exactly `resolve` and read GREEN.
        'bash .github/scripts/auto-file-issue.sh $(printf \'res%s\' olve) --title x',
        'bash .github/scripts/auto-file-issue.sh $(printf \'%s%s\' re solve) --title x',
        'bash .github/scripts/auto-file-issue.sh $(printf \'re%s\' solve) --title x',
        'bash .github/scripts/auto-file-issue.sh $(printf \'resolve%s\' \'\') --title x',
        # ⛔ THE VALUE IS RESOLVED WITH THE BINDINGS IN HAND, AT STORE TIME (#15023 review
        # round 12, P1 — MEASURED at `028bb17`). Flattening the stored value with no `env`
        # stripped its quotes BEFORE the expansion, gluing `$v` to the letters that follow
        # and storing the single unresolved name `$vlve` — GREEN, while bash stores
        # `resolve` and hands it over (recording stub: `resolve --title t`). The braced twin
        # `"${v}lve"` was already RED, so the pair disagreed only on the spelling.
        'v_probe=reso; v_probe="$v_probe"lve; '
        'bash .github/scripts/auto-file-issue.sh "$v_probe" --title t',
        'v_probe=reso; v_probe=$v_probe"lve"; '
        'bash .github/scripts/auto-file-issue.sh "$v_probe" --title t',
        # ⛔ A DIRECTIVE WITH NO OPERAND LEFT IS THE EMPTY STRING (#15023 review round 12,
        # P1 — MEASURED). Bash emits `resolve` for `printf '%s%s' resolve` — the second
        # directive substitutes nothing — and the template walk indexed past the operand
        # list and raised IndexError, so the pin owed NO VERDICT on a live red-arm resolve.
        'bash .github/scripts/auto-file-issue.sh $(printf \'%s%s\' resolve) --title t',
    ])
    def test_the_pin_refuses_it(self, mutant, tmp_path, monkeypatch):
        body = WORKFLOW.read_text(encoding="utf-8")
        lines = body.splitlines(keepends=True)
        # ⛔ THE RED ARM'S FIRST LINE IS DERIVED, NOT SPELLED (#15023 review cycle 5, P2).
        # The arm's `fi` is found by `if`/`fi` depth; the mutant goes on the line AFTER it,
        # preserving that line's own indentation so a re-indented step still works.
        _start, _end = _green_arm_line_span(lines)
        assert _end + 1 < len(lines), (
            "the RED arm's start line is not identifiable, so this row cannot say where "
            "it inserted the mutant — the evidence would be about a different line")
        _target = lines[_end + 1]
        _indent = _target[: len(_target) - len(_target.lstrip())]
        mutated = tmp_path / "consent-key-drift.yml"
        lines.insert(_end + 1, f"{_indent}{mutant}\n")
        mutated.write_text("".join(lines), encoding="utf-8")
        monkeypatch.setitem(globals(), "WORKFLOW", mutated)
        with pytest.raises(AssertionError, match="RED reading"):
            TestARedReadingStillFailsLoudly().test_no_ledger_resolve_is_reachable_from_a_red_reading()

    def test_a_resolve_in_the_guards_OWN_else_branch_is_refused(self, tmp_path, monkeypatch):
        """⛔ `else` IS THE NEGATION OF THE GATE, SO IT RUNS ON A RED READING (#15023 review
        cycle 5, P1 — MEASURED).

        The arm's extent is the whole `if … fi` span, so a resolve written in the guard's own
        negative branch was classified INSIDE and the pin certified GREEN on the exact #2140
        hazard it exists to refuse:

            if [ "${RC:-}" = "0" ]; then … else resolve_ledger … fi

        MEASURED before the fix, on a copy with that branch added: `_ledger_resolve_scan` →
        `outside == []`, the real pin PASSED, the suite was `69 passed`. ⛔ A LATER REVIEW
        FOUND THIS ROW'S RUNTIME CLAIM WAS NOT WHAT IT LOOKED LIKE (#15023 review cycle 11,
        P3 — MEASURED): `resolve_ledger` is defined INSIDE the green arm, so on the RED path
        this branch runs `resolve_ledger: command not found` (masked by `|| true`) and
        closes no ledger — the canary title the stub log held came from the later `file`
        call. What the row grades is the SCAN's classification, which is the rule; the
        end-to-end runtime leg is graded by the rows that spell the substrate call directly
        (`bash …/auto-file-issue.sh resolve …`, e.g. the balanced-one-liner row below), and
        `<rc>` in this docstring is no longer claimed as evidence of a dispatched resolve.

        The branch is inserted BEFORE the arm's closing `fi`, located by the arm span — not
        by a literal, so the row survives a re-indent of the step.
        """
        body = WORKFLOW.read_text(encoding="utf-8")
        lines = body.splitlines(keepends=True)
        _start, _end = _green_arm_line_span(lines)
        # ⛔ DERIVE THE INDENT — do not hard-code the step's ten spaces (#15023 review, P2
        # — MEASURED). A pure `+2` re-indent of the step (parsed `run:` byte-identical) left
        # this row's 10-space `else` outside the block scalar and red the suite with a YAML
        # `ParserError` — the exact class the sibling rows were fixed for one commit earlier.
        _ind = lines[_end][: len(lines[_end]) - len(lines[_end].lstrip())]
        lines[_end:_end] = [
            f"{_ind}else\n",
            f'{_ind}  resolve_ledger "$drift_title" "ELSE-BRANCH" || true\n',
        ]
        mutated = tmp_path / "consent-key-drift.yml"
        mutated.write_text("".join(lines), encoding="utf-8")
        monkeypatch.setitem(globals(), "WORKFLOW", mutated)
        # NON-VACUITY: the branch really is inside the `if … fi` span, so a scan that only
        # asks "is this line between the guard and its `fi`" MUST accept it. If it does not,
        # this row is grading the wrong thing.
        #
        # ⛔ ASSERT THE INSERTED LINE'S POSITION, NOT `_s < _e` (#15023 review, P3 —
        # MEASURED). `_green_arm_line_span` only ever returns `(start, j)` with `j >= start + 1`,
        # so `assert _s < _e` is a TAUTOLOGY — it was measured still passing with the branch
        # inserted AFTER the span, where the row is green for the unrelated reason that the
        # resolve is simply outside the block. The position of the branch is what makes the
        # row mean what its name says.
        _s, _e = _green_arm_line_span(mutated.read_text(encoding="utf-8").splitlines())
        _else_at = next(
            _i for _i, _ln in enumerate(
                mutated.read_text(encoding="utf-8").splitlines())
            if _ln.strip() == "else")
        assert _s < _else_at < _e, (
            "the crafted `else` is NOT inside the guard's `if … fi` span, so this row is "
            f"grading a resolve that is merely outside the block: span=({_s}, {_e}), "
            f"else at {_else_at}")
        with pytest.raises(AssertionError, match="RED reading"):
            TestARedReadingStillFailsLoudly().test_no_ledger_resolve_is_reachable_from_a_red_reading()

    def test_a_reference_GLUED_to_literal_text_is_expanded_before_the_strip(self):
        """⛔ `_flatten` STRIPPED THE QUOTES BEFORE EXPANDING THE BINDINGS (#15023 review
        cycle 11, P2/A — MEASURED, and the class cycle 8 named).

        bash concatenates the parts of ONE word, so `"$x"lve` with `x=reso` is `resolve`.
        Flattening first produced the SINGLE token `$xlve`, which no binding matches, so the
        line read GREEN while the substrate received `resolve` — a false PASS on the RED arm,
        and undeclared: `_expand_bindings`' residual list names `${v%pat}`, `${!name}`,
        `read -r` and `printf -v`, not this. The fold one paragraph up already documents the
        same ordering rule for substitutions.

        Both directions are asserted here, on `_ledger_resolve_scan` (which is what the pin
        consults): the two GLUED spellings are entry points to bash, and the two near-misses
        below are NOT, so the fix cannot have manufactured a match by expanding more
        aggressively than bash does.
        """
        lines = _script().splitlines()
        _, _end = _green_arm_line_span(lines)

        def _outside_for(line: str) -> list[tuple[int, str]]:
            mutated = "\n".join([*lines[:_end + 1], "  " + line, *lines[_end + 1:]]) + "\n"
            return _ledger_resolve_scan(mutated)[1]

        for glued in (
            'x_probe=reso; bash .github/scripts/auto-file-issue.sh "$x_probe"lve --title x',
            'x_probe=reso; bash .github/scripts/auto-file-issue.sh $x_probe"lve" --title x',
        ):
            assert _outside_for(glued), (
                "a reference GLUED to literal text was expanded after the quote strip, so "
                f"the word became `$x_probe`+`lve` and matched nothing: {glued!r} is a live "
                "red-arm resolve to bash and read GREEN here")

        # NEGATIVE CONTROLS — bash passes a DIFFERENT word in both, so both must stay
        # outside-free: the first binds `resolvex`, the second appends an `x` to it.
        for control in (
            'x_probe=resolvex; bash .github/scripts/auto-file-issue.sh "$x_probe" --title x',
            'x_probe=resolve; bash .github/scripts/auto-file-issue.sh "$x_probe"x --title x',
        ):
            assert not _outside_for(control), (
                "the binding expansion now fabricates a `resolve` from a word bash does NOT "
                f"pass as one — a false BLOCK: {control!r}")

    @pytest.mark.parametrize("branch", [
        # the guard's own `else`, on its own line
        ["  else"],
        # ⛔ `fi; else` IS VALID BASH: that closer belongs to an INNER `if`, and the
        # `else` after it is the GUARD's (#15023 review, P1 — MEASURED). Evaluating the
        # depth at the LINE START read depth 2 and missed the branch entirely.
        ["  if [ -n \"${VERDICT:-}\" ]; then", "    :", "  fi; else"],
        # ⛔ …and ONLY THE FIRST `else` WAS EXAMINED (#15023 review, P1 — MEASURED, a
        # REGRESSION against the parent): when the first one is a nested one-liner's
        # branch, the guard's later `else` on the SAME line was never looked at.
        ["  : ; if true; then :; else :; fi; else"],
        ["  fi; elif :; then"],
        # ⛔ AN ARGUMENT `fi` IS NOT A CLOSER — AND AN `else` SHARING ITS LINE WITH ONE WAS
        # MISSED (#15023 review round 24, P1/A — MEASURED). `: fi;` passes the word `fi` to
        # the `:` builtin, which runs and returns; the `else` after it belongs to the GUARD.
        # Counting that `fi` as a closer made `_d_pre` 2 instead of 1, the branch was never
        # located, and the pin certified GREEN while the recording stub received
        # `resolve --title t` (rc=0). Round 23 fixed the END-OF-LINE accounting and left the
        # PREFIX count; this row grades the shared predicate that now covers both, and it
        # reds if either site regresses.
        ["  : fi; else"],
        ["  : fx; else"],
        # ⛔ AND THE SAME ARGUMENT-`fi` HOLES ONCE MORE, THROUGH THE `then`/`do` MEMBERS OF
        # THE COMMAND-POSITION SET (#15023 review round 25, P1/A — MEASURED). An opener
        # immediately before a real closer is UNGRAMMATICAL (`bash -c 'if true; then fi; fi'`
        # -> rc 2), so accepting `then`/`do` as separators could only ever match an ARGUMENT:
        # `echo then fi; else …` and `echo do fi; else …` read the argument `fi` as a closer,
        # `_d_pre` came back 0 instead of 1, the guard's `else` was never located, and the
        # pin certified GREEN while bash closed the ledger (`STUB GOT: resolve --title t`).
        # These rows red if either member is put back.
        ["  echo then fi; else"],
        ["  echo do fi; else"],
        ["  printf '%s' then fi; else"],
        # ⛔ AND THE LAST THREE MEMBERS ROUNDS 24/25 LEFT IN THE SET (#15023 review round 26,
        # P1/A — MEASURED, then round 27 corrected WHICH of them were live). `{`, `(` and
        # `else` are the same class as `then`/`do`: an opener immediately before a REAL closer
        # is a syntax error in bash, so each can only ever match an ARGUMENT.
        #
        # ⛔ `{` AND `else` LEFT LIVE FALSE PASSes — `echo { fi; else <resolve>` and
        # `echo .else fi; else <resolve>` both read GREEN on artifacts `bash -n` accepts
        # (rc 0) that really closed the ledger (`STUB GOT: resolve --title t`). `.else`
        # matters because the branch detector's `(?<![\w.])` excludes it while `\belse\b`
        # still matched — the two readers disagreed about whether the same word is reserved.
        #
        # ⛔ `(` DID NOT, and saying it did was a false claim (#15023 review round 27, P2/B —
        # MEASURED): `echo ( fi; else` is `bash -n` rc **2**, so that member could only
        # mis-count on an artifact bash REJECTS, and the one valid-bash spelling of an
        # argument `fi` after `(` is a `case` pattern's optional paren (`case $x in ( fi ) …`),
        # whose tail ` )` `_FI_CLOSER_TAIL_RE` already refuses. It was dead in both
        # directions. The row stays as a unit row for the predicate; what is corrected is the
        # claim that it graded a live hazard.
        #
        # The separator set is now `;` `|` `&` and start-of-line, and these rows red if any
        # member is put back.
        ["  echo { fi; else"],
        ["  echo ( fi; else"],
        ["  echo .else fi; else"],
    ])
    def test_every_spelling_of_the_guards_OWN_branch_is_refused(
            self, branch, tmp_path, monkeypatch):
        """⛔ THESE ROWS EXIST BECAUSE THE TOLERANCES WERE UNGRADED (#15023 review, P2 —
        MEASURED). Reverting ONLY the spelled-out keyword alternation, or ONLY the
        token-position depth, left `71 passed` — a claim in a comment with nothing that can
        fail. Each row below reds on its own revert, and only on it.
        """
        body = WORKFLOW.read_text(encoding="utf-8")
        lines = body.splitlines(keepends=True)
        _start, _end = _green_arm_line_span(lines)
        _ind = lines[_end][: len(lines[_end]) - len(lines[_end].lstrip())]
        lines[_end:_end] = (
            [f"{_ind}{_ln.strip()}\n" for _ln in branch]
            + [f'{_ind}  resolve_ledger "$drift_title" "BRANCH-{len(branch)}" || true\n'])
        mutated = tmp_path / "consent-key-drift.yml"
        mutated.write_text("".join(lines), encoding="utf-8")
        monkeypatch.setitem(globals(), "WORKFLOW", mutated)
        with pytest.raises(AssertionError, match="RED reading"):
            TestARedReadingStillFailsLoudly().test_no_ledger_resolve_is_reachable_from_a_red_reading()

    def test_a_nested_one_line_else_INSIDE_the_arm_is_not_the_guards(self):
        """⛔ A NESTED `if …; else resolve…; fi` INSIDE THE ARM RUNS ONLY WHEN `RC == 0`
        (#15023 review, P2 — MEASURED). Judging the depth at the line start made it look
        like the GUARD's branch and red the pin with "reachable from a RED reading" — a
        diagnosis false about the artifact. This row is the false-BLOCK direction of the
        same sequencing defect, and it reds on the revert.
        """
        lines = _script().splitlines()
        _start, _end = _green_arm_line_span(lines)
        nested = 'if [ -z "${VERDICT:-}" ]; then :; else resolve_ledger "t" "w"; fi'
        mutated = "\n".join([*lines[:_end], "  " + nested, *lines[_end:]]) + "\n"
        _, outside = _ledger_resolve_scan(mutated)
        assert outside == [], (
            "a NESTED one-line `if …; else resolve_ledger …; fi` inside the green arm was "
            "reported as reachable from a RED reading, but that branch runs only when "
            f"`RC == 0` — a false BLOCK: {outside!r}")

    def test_a_legal_arm_line_whose_argument_is_the_word_fi_still_spans(self):
        r"""⛔ AN ARGUMENT `fi` IS NOT A CLOSER IN THE SPAN READER EITHER (#15023 review round
        24, P3/B — MEASURED).

        The span reader counts `\bfi\b` + `_FI_CLOSER_TAIL_RE` anywhere on a line that STARTS
        with `if`, so an ARGUMENT `fi` on such a line was read as a closer and the depth went
        negative: `if true; then echo fi; fi` inside the arm raised "the green arm's … has no
        closing `fi` THIS SCAN CAN READ (depth was -2 …)" while the arm does close and the
        red-arm resolve is reachable. Bash runs that line as a no-op: `echo` receives the
        word `fi`, and the real closer is the second `fi`. Fail-closed, so category B — but
        the diagnosis is measurably FALSE about the artifact, and it is the same root as the
        P1 this round closed in the else-branch walk.

        MEASURED both directions: with `_fi_closes` the span is read; with the tail-only test
        restored this raises.
        """
        lines = _script().splitlines()
        _start, _end = _green_arm_line_span(lines)
        for harmless in ("if true; then echo fi; fi", "if true; then x=fi; fi",
                         "if true; then printf '%s' fi; fi"):
            mutant = [*lines[:_end], "  " + harmless, *lines[_end:]]
            _s, _e = _green_arm_line_span(mutant)
            assert _s < _e, (
                "the arm's span collapsed on a legal line whose ARGUMENT is the word `fi` "
                f"— an argument is not a closer: {harmless!r} -> ({_s}, {_e})")
            _, outside = _ledger_resolve_scan("\n".join(mutant))
            assert outside == [], (
                "a legal `if …; then <cmd> fi; fi` arm line made the scan red a correct "
                f"artifact — a false BLOCK with a false diagnosis: {harmless!r} -> {outside!r}")

    def test_a_case_pattern_fi_is_not_a_closer_so_the_tail_half_is_graded(self):
        r"""⛔ THE **TAIL** HALF OF `_fi_closes` WAS UNGRADED, AND IT IS LOAD-BEARING FOR THE
        A DIRECTION (#15023 review round 25, P2/A — MEASURED).

        `_fi_closes` is a conjunction: the token must be in COMMAND POSITION **and** carry an
        attributably empty tail (`_FI_CLOSER_TAIL_RE`). Round 24 graded the command-position
        half at all three sites and never the tail half — neutering the tail conjunct left the
        suite at `147 passed`, and under that mutated predicate this artifact reads GREEN:

            case x in a|fi) :;; esac; else bash …/auto-file-issue.sh resolve --title t

        `bash -n` accepts it (rc 0) and it really closes the ledger (`STUB GOT: resolve
        --title t` on the RED path). `fi)` here is a `case` PATTERN, not a closer — the file's
        own comment at `_FI_CLOSER_TAIL_RE` says so, and nothing graded it.

        MEASURED both directions: shipped → the line is OUTSIDE the arm (RED); tail conjunct
        removed → `outside == []` and the pin certifies GREEN.
        """
        lines = _script().splitlines()
        _start, _end = _green_arm_line_span(lines)
        for pattern in ("case x in a|fi) :;; esac", "case x in fi) :;; esac",
                        "case x in *fi) :;; esac"):
            arm_line = (f"{pattern}; else "
                        "bash .github/scripts/auto-file-issue.sh resolve --title t")
            mutant = [*lines[:_end], "  " + arm_line, *lines[_end:]]
            _, outside = _ledger_resolve_scan("\n".join(mutant))
            assert outside, (
                "a `case` PATTERN spelled `fi` was read as a closer, so the guard's `else` "
                "sharing its line was classified INSIDE and a resolve that runs on a RED "
                f"reading was certified GREEN: {arm_line!r}. Got: {outside!r}")

    def test_an_argument_if_does_not_inflate_the_arms_depth(self):
        r"""⛔ THE OPENER SIDE HAD NO COMMAND-POSITION DISCIPLINE (#15023 review round 27,
        P1/A — MEASURED, and PRE-EXISTING: the same artifact read GREEN at two earlier heads).

        Round 26 gave the CLOSER command-position discipline and left the OPENER alone, so
        `_IF_OPENER_RE` counted an `if` that is an ARGUMENT. One arm line then inflates the
        derived depth by +2 while bash's own depth change is 0, and two `fi`-only lines in the
        red arm (here-document BODIES — text, not code) absorb the inflation and supply the
        depth-0 `fi` the span reader takes as the arm's end — FIVE LINES PAST the real one. A
        literal-path substrate `resolve` below the guard is then classified INSIDE:

            49| if [ "${RC:-}" = "0" ]; then
            50|   if true; then echo if ; echo if ; fi     <- 3 opens to the reader, net 0 to bash
           205| fi                                          <- the arm's REAL end
           206| cat <<'X' / fi / X                          <- here-doc text
           209| bash …/auto-file-issue.sh resolve --title t --why w || true
           210| cat <<'Y' / fi / Y
           212| body="$(mktemp)"

        `bash -n` rc 0; the stub received `resolve --title t --why w`; the pin certified GREEN
        and the whole suite was `154 passed`. That is the #2140 hazard: the monitor closes its
        own alert on the reading that says the drift is real.

        ⛔ AND ROUND 27's FIX WAS STILL FAIL-OPEN (#15023 review round 28, P0/A — MEASURED).
        It widened a PREFIX REGEX with `\bthen\b|\bdo\b|\belse\b|\{|\(`, and a regex over
        the prefix cannot tell a RESERVED WORD from an ARGUMENT of the same word. So
        `if true; then echo else if ; fi` (bash rc 0) STILL inflated the depth by +2: the
        trailing `else` matched, the `if` counted, and with the same two here-document `fi`
        bodies the arm ran to step line 211 against a real end of 205 — the injected resolve at
        209 classified INSIDE, `outside == []`, the closure pin GREEN, **155 passed**, and
        `STUB GOT: resolve --title t --why w`. `echo do if`, `echo then if`, `echo { if`,
        `echo .else if` are all the same. Every such spelling is refused below.
        ⛔ SO THE PREDICATE IS RECURSIVE, NOT A REGEX — `_in_command_position` strips the word
        or separator immediately before the `if` and asks the same question of the remainder,
        because `then`/`do`/`else`/`(`/`{` are in command position only if THEY are. The
        asymmetry with the closer survives and is real (`then fi` is a syntax error, `then if`
        is not — `if true; then if false; then :; fi; fi` rc 0), so the two predicates are not
        one. ⛔ AND `( if … )` IS NOT NEUTRAL: a mid-line opener is DELIBERATELY REFUSED (see
        the "MID-LINE `if` BLOCK OPENER" assertion), which is the fail-closed direction; the
        legal set below is the opener-at-line-start family.
        """
        script = _script()
        lines = script.splitlines()
        _base_start, _base_end = _green_arm_line_span(lines)
        # …EVERY argument spelling measured: must NOT inflate, and the here-doc bodies must
        # NOT extend the arm over the resolve below the guard.
        for spelling in ("echo if",
                         "echo else if",
                         "echo do if",
                         "echo then if",
                         "echo { if",
                         "echo .else if",
                         # the two-argument and pipeline spellings the reviewer probed
                         "echo if ; echo if",
                         "true | echo else if",
                         # the three operator contexts: `if` is an operand there, not a keyword
                         "echo x && [[ 1 == 1 && if ]]",
                         "echo x && (( 1 && if ))",
                         "case x in a| if ) : ;; esac",
                         # a reserved word as a branch BODY suffix — the fail-open shape
                         ":; else dodo if"):
            inflated = [*lines[:_base_start + 1],
                        f"  if true; then {spelling} ; fi",
                        *lines[_base_start + 1:]]
            _s2, _e2 = _green_arm_line_span(inflated)
            assert _e2 <= _base_end + 1, (
                f"an ARGUMENT `if` ({spelling!r}) inflated the arm's derived depth, so the "
                f"span runs past the arm's real end: ({_s2}, {_e2}) vs baseline "
                f"({_base_start}, {_base_end})")
            mutant = [*inflated[:_e2 + 1],
                      "cat <<'X'", "fi", "X",
                      "bash .github/scripts/auto-file-issue.sh resolve --title t --why w "
                      "|| true",
                      "cat <<'Y'", "fi", "Y",
                      *inflated[_e2 + 1:]]
            _, outside = _ledger_resolve_scan("\n".join(mutant))
            assert outside, (
                "a literal-path substrate resolve BELOW the guard was classified INSIDE the "
                f"arm for the argument spelling {spelling!r} — the arm's end is being taken "
                f"past its real one: {outside!r}")
        # ⛔ AND A PER-LINE MATRIX ON THE PREDICATE ITSELF, because the end-to-end row above
        # cannot reach every member: dropping `else` or `do` from the reserved-word tuple left
        # the whole suite green before this matrix existed (#15023 review round 28, P1/B —
        # MEASURED). Each `(line, expected)` pair is an op/opener count bash confirms.
        for line, expected in (
                ("if true; then echo else if ; fi", 1),
                ("if true; then echo do if ; fi", 1),
                ("if true; then echo then if ; fi", 1),
                ("if true; then echo { if ; fi", 1),
                ("if true; then echo .else if ; fi", 1),
                ("if true; then if false; then :; fi; fi", 2),
                ("if true; then for x in 1; do if true; then :; fi; done; fi", 2),
                # `else` is the member no end-to-end row can reach on its own: dropping it
                # from the tuple left the suite green until this pair existed (#15023 review
                # round 28, P1/B — MEASURED). `bash -n` rc 0.
                ("if true; then :; else if false; then :; fi; fi", 2),
                ("if true; then :; else if false; then :; else :; fi; fi", 2),
                ("if true; then : && if false; then :; fi; fi", 2),
                ("if true; then { if false; then :; fi; }; fi", 2),
                ("if true; then :; fi", 1),
                ("x=1 && if true; then :; fi", 1),
                ("( if true; then :; fi )", 1),
                ("if true; then echo if ; echo if ; fi", 1),
                # `|` puts the next word in command position — dropping it from the predicate
                # made the span reader take the arm's end 150 lines early (#15023 review
                # round 28, P2/B — MEASURED; `bash -n` rc 0 for the two-line artifact).
                ("true | if false; then : ", 1),
                ("if true | if false; then : ", 2),
                # ⛔ THE ARGUMENT-TAIL BRANCH IS THE ONE DECIDER THE ROUND-28 MATRIX LEFT
                # UNGRADED (#15023 review round 29, P1/A — MEASURED): deleting it (`if head
                # and …` -> `if False`) left `155 passed`, and INVERTING it (`return False`
                # -> `return True`) — the fail-open direction — also left `155 passed`, while
                # `echo dodo if` then inflated the depth exactly like the P0 spellings. ⛔ THESE
                # THREE ROWS GRADE THE **INVERSION** DIRECTION ONLY — NOT THE DELETION (#15067
                # review finding 2, P3/B — MEASURED at df006879d2b by deleting the branch from
                # the shipped predicate: all three stay GREEN, because the recursion already
                # returns False by another route — `echo do` recurses to `echo ` and then
                # `echo`, and a bare `$`/`_` tail ends the recursion the same way). The row
                # that reds on REMOVAL is `else dodo if ;` below. They are a reserved word
                # GLUED to an argument (`dodo` ends in `do`, `$do`, `_else`) — which is the
                # shape they exercise, not the mutation they detect.
                ("if true; then echo dodo if ; fi", 1),
                ("if true; then echo $do if ; fi", 1),
                ("if true; then echo _else if ; fi", 1),
                # ⛔ THE SHAPE THE DELETED GUARD ACTUALLY DECIDED (#15067 review rounds 30-31,
                # P0/A + P3/B — MEASURED): a reserved word AS A SUFFIX OF A BRANCH BODY.
                # `dodo` ends in `do`, so without the guard the recursion strips `do`, then
                # `do`, and reaches `else` -> `;` -> True, counting an `if` that bash reads as
                # `dodo`'s ARGUMENT (`bash -n` rc 0; `bash -c '…; else dodo if ; fi; echo
                # AFTER'` prints AFTER).
                # ⛔ AND ONLY `dodo` DISCRIMINATES ON REMOVAL — the next two rows red on
                # INVERSION only, because `head[-1] in "_$}"` already answers them by another
                # route. Said here so the rows are not read as three equivalent grades.
                ("if true; then :; else dodo if ; fi", 1),
                ("if true; then :; else $do if ; fi", 1),
                ("if true; then :; else _else if ; fi", 1),
                # ⛔ AND THE THREE NON-SEPARATOR CONTEXTS THE SAME ROUND MEASURED (P0/A):
                # `&&`/`|` there are OPERATORS and the `if` is an OPERAND/pattern, so the
                # token must NOT count — bash -n rc 0 for all three.
                ("if [[ 1 == 1 && if ]]; then :; fi", 1),
                ("if (( 1 && if )); then :; fi", 1),
                ("if x; then case $x in a| if ) : ;; esac; fi", 1)):
            counted = sum(1 for mm in _IF_OPENER_RE.finditer(line) if _if_opens(line, mm))
            assert counted == expected, (
                f"the OPENER predicate counted {counted} opener(s) in {line!r}, bash has "
                f"{expected} — an argument `if` inflates the depth (fail-open) or a real "
                "nested `if` is dropped (fail-closed refusal)")
        # …and the legal spellings must still count, or the fix would false-BLOCK a nested
        # `if` and refuse an ordinary artifact.
        # ⛔ A MID-LINE OPENER IS DELIBERATELY REFUSED, NOT COUNTED — `( if … )` raises the
        # documented "MID-LINE `if` BLOCK OPENER" assertion (a silent span there would widen
        # the arm). So the legal set below is the OPENER-AT-LINE-START family only; the
        # mid-line refusal is graded by its own row and is not a false BLOCK.
        for legal in ("if true; then if false; then :; fi; fi",
                      "if true; then :; fi",
                      "if true; then echo if; fi",
                      "if true; then if false; then if true; then :; fi; fi; fi"):
            probe = [*lines[:_base_start + 1], "  " + legal, *lines[_base_start + 1:]]
            try:
                _s3, _e3 = _green_arm_line_span(probe)
            except AssertionError as exc:
                raise AssertionError(
                    "a BALANCED legal arm line was refused after openers gained command-"
                    f"position discipline — false BLOCK on ordinary bash: {legal!r}: {exc}"
                ) from exc
            assert _e3 == _base_end + 1, (
                f"a balanced legal arm line moved the arm's end: {legal!r} -> ({_s3}, {_e3}) "
                f"vs baseline ({_base_start}, {_base_end})")

    def test_a_closer_on_an_ordinary_line_is_counted(self):
        r"""⛔ THE SPAN READER ATTRIBUTED A LINE'S `fi` ONLY WHEN THE LINE STARTED WITH `if` OR
        WAS *EXACTLY* `fi; …` (#15067 review round 31, P0/A — MEASURED; round 32, P1/A, found
        the fix UNGRADED). A `fi` spelled on any other line — `: ; fi`,
        `done < "$errf" || true; fi` — contributed NOTHING even after `_fi_closes` accepted it,
        while bash closes the block right there. Net arm depth then ran +1 against bash, the
        guard's real `fi` was consumed as an inner closer, and the derived end landed on the
        NEXT depth-0 `fi`:

            arm: … `  : ; fi`                       (closes the arm in bash)
            arm: … `fi`                             (the guard's real closer)
            RED: `  time if true; then`
            RED: `    bash …resolve --title t --why w || true`
            RED: `  fi`

        ⛔ AND THE SPELLING THIS ROW BUILDS IS `bash -n` **rc 2** (measured: inserting `  : ; fi`
        at the guard's closer position makes the original `fi` stray — `syntax error near
        unexpected token`). The paragraph above describes the artifact CLASS, not this exact
        mutant: the row grades the READER by asserting the derived end is the ordinary-line
        `fi`, which reds under the old gating. An rc-0 mutant of the same class is graded by
        `test_the_red_arm_scan_is_graded_on_crafted_inputs`.
        ⛔ AND REVERTING THE FIX LEFT `155 passed` TOO, because no row read the arm's extent on
        an artifact where a closer sits on an ordinary line — which is what this row does.
        """
        script = _script()
        lines = script.splitlines()
        _base_start, _base_end = _green_arm_line_span(lines)
        # the arm's own last `fi`, taken from the baseline span
        closer = [*lines[:_base_end], "  : ; fi", *lines[_base_end:]]
        _s2, _e2 = _green_arm_line_span(closer)
        assert _e2 == _base_end, (
            "a `fi` on an ordinary line was NOT counted as a closer: the derived arm end is "
            f"{_e2} but bash closes the arm at {_base_end} — the depth then runs one high "
            "against bash and the end lands on the NEXT readable `fi`")
        # …and the end being right is what keeps the red arm OUTSIDE.
        mutant = [*closer[:_e2 + 1],
                  "  time if true; then",
                  "    bash .github/scripts/auto-file-issue.sh resolve --title t "
                  "--why w || true",
                  "  fi",
                  *closer[_e2 + 1:]]
        _, outside = _ledger_resolve_scan("\n".join(mutant))
        assert outside, (
            "a resolve on the RED arm was classified INSIDE because an ordinary-line `fi` "
            f"was not counted as a closer: {outside!r}")

    def test_the_else_walk_reads_a_closer_on_an_ordinary_line_too(self):
        r"""⛔ THE TWO READERS MUST USE ONE GRAMMAR, AND ROUND 31 GAVE IT TO ONLY ONE OF THEM
        (#15067 review round 32, P2/B — MEASURED). `_green_arm_line_span` began counting a
        closer on EVERY line; the guard's else-branch walk kept the old `^if`/bare-`fi`
        gating. A semantics-free reflow of one nested `fi` (`    fi` -> `    echo x ; fi`) then
        made the two disagree: the span reader still returns the arm, the walk cannot locate
        the guard's `else`, and a substrate `resolve` sitting in that NEGATIVE branch — the
        branch that runs on the RED reading — was classified INSIDE and the scan read GREEN,
        with `bash -n` rc 0 and the RC=1 run's stub receiving `resolve … --why …`.

        This row is what makes the twin's clause graded: reverting it to the old gating leaves
        the whole suite green, which is how the divergence shipped in the first place.
        """
        script = _script()
        lines = script.splitlines()
        _base_start, _base_end = _green_arm_line_span(lines)
        nested = [j for j in range(_base_start + 1, _base_end) if lines[j].strip() == "fi"]
        assert nested, "the shipped arm has no nested `fi` — this row would grade nothing"
        # ⛔ THE GUARD HAS NO `else` IN THE SHIPPED STEP, so this row must BUILD one — the
        # round-32 cut searched FORWARD for `else` and found the RED ARM's own
        # (`if [ -s /tmp/consent-key.json ]; then … else … fi`), where in/out is IDENTICAL
        # with and without the fix, so the behavioural assertion graded nothing (#15067
        # review round 33, P2/B — MEASURED). The guard's closer is turned into
        # `else <resolve> fi` instead; measured: shipped -> `outside=[203]` (RED), old
        # gating -> `outside=[]` (GREEN).
        mutant = list(lines)
        mutant[nested[0]] = "    echo x ; fi"
        mutant[_base_end] = "else"
        mutant.insert(
            _base_end + 1,
            "  bash .github/scripts/auto-file-issue.sh resolve --title t --why w || true")
        mutant.insert(_base_end + 2, "fi")
        _, outside = _ledger_resolve_scan("\n".join(mutant))
        assert outside, (
            "a substrate resolve in the guard's NEGATIVE branch — the branch that runs on a "
            "RED reading — was classified INSIDE after an ordinary-line `fi` reflow: the two "
            "readers disagree about the arm's extent and the disagreement is silent")
        # ⛔ AND THE ONE-GRAMMAR PROPERTY IS PINNED DIRECTLY, because the row above can still
        # be satisfied by a walk that reaches the `else` through its own `_d_pre` arithmetic
        # (#15067 review round 32, P2/B — MEASURED: reverting the twin left `157 passed`).
        # ✅ UPDATED when the two readers were unified onto ONE shared walk (#15067 review
        # findings 1-2, P2): the invariant is no longer "both sources carry the same clause",
        # it is "both sources advance their depth through `_arm_depth_through` and neither
        # keeps a private end-of-line rule". Stated as source, not as behaviour, for the
        # reason above: the behavioural row alone has a second path to a green result.
        import inspect as _inspect

        _span_src = _inspect.getsource(_green_arm_line_span)
        _walk_src = _inspect.getsource(_ledger_resolve_scan)
        for _name, _src in (("_green_arm_line_span", _span_src),
                            ("_ledger_resolve_scan/_guard_else_start", _walk_src)):
            assert "_arm_depth_through(" in _src, (
                f"{_name} no longer advances the arm's depth through the ONE shared walk — "
                "the two readers are back on different grammars, and that divergence is "
                "silent (it classified a resolve in the guard's negative branch INSIDE)")
            for _private in ('elif re.fullmatch(r"fi\\s*(?:;.*)?", _stripped_line)',
                             "depth += _opens - _closers",
                             "_depth += _opens - _closers"):
                assert _private not in _src, (
                    f"{_name} still keeps a PRIVATE end-of-line rule ({_private!r}) next to "
                    "the shared walk — two grammars again, and the disagreement is silent")

    def test_a_keyword_split_across_a_continuation_is_still_read(self):
        r"""⛔ BASH DELETES THE `\`-NEWLINE PAIR BEFORE IT TOKENIZES, SO A KEYWORD SPLIT ACROSS
        A CONTINUATION IS THE KEYWORD (#15067 review round 34, P1/A — MEASURED, both halves).

        The arm readers walked PHYSICAL lines, so `els\` + `e` was two fragments, neither of
        which is the reserved word — and a substrate `resolve` in the guard's NEGATIVE branch
        (the branch that runs on the RED reading) read INSIDE. Measured on the checked-in
        step, `bash -n` rc 0, the RC=1 run's stub receiving `resolve --title t --why w`,
        `_ledger_resolve_scan` returning `outside == []` (GREEN) and the whole suite passing
        at 159. The same root hid a split `f\` + `i` closer and a split `i\` + `f` opener.

        `printf 'if false; then :; els\<newline>e echo RED; fi' | bash` prints `RED`: the
        joined word really is the reserved `else`. Both readers now walk
        `_step_logical_spans`, and these two artifacts red if either goes back to physical
        lines.
        """
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        _resolve = ("  bash .github/scripts/auto-file-issue.sh resolve --title t "
                    "--why w || true")
        # (1) the guard's branch spelled with the keyword split across a continuation
        split_else = [*lines[:_end], "els\\", "e", _resolve, "fi", *lines[_end + 1:]]
        _, outside = _ledger_resolve_scan("\n".join(split_else))
        assert outside, (
            "a substrate resolve in the guard's NEGATIVE branch was classified INSIDE when "
            "the branch keyword was split across a `\\`-continuation (`els\\` + `e`) — bash "
            "joins the pair and runs it, so that resolve runs on a RED reading")
        # (2) the same root on the OTHER two keywords: a split closer and a split opener.
        # Measured on the shipped step (`f\` + `i` for the guard's closer, `i\` + `f` for a
        # red-arm opener): the arm's derived end ran to the red arm's own `fi`, and the
        # `resolve` there read INSIDE. Graded here as the ARM EXTENT, which is the part the
        # reader owns — the red-arm pin itself is graded elsewhere.
        split_both = [*lines[:_end], "f\\", "i", *lines[_end + 1:]]
        _s2, _e2 = _green_arm_line_span(split_both)
        assert _e2 == _end, (
            "a guard closer split across a continuation (`f\\` + `i`, which bash deletes "
            f"into `fi`) was not read: derived end {_e2}, bash's closer sits on physical line "
            f"{_end}. One missed closer moves the arm's end onto whatever the red arm holds")

    def test_a_case_pattern_spelled_else_is_not_the_guards_branch(self):
        r"""⛔ A `case` PATTERN CAN BE THE WORD `else`, AND THE GUARD'S BRANCH CANNOT
        (#15067 review round 34, P2/B — MEASURED, and UNGRADED until this row).

        The `else`/`elif` matcher accepted the word before a pattern's `)`, so a
        semantics-neutral block inside the green arm

            case "${VERDICT:-x}" in
              else ) : ;;
            esac

        made the walk return that line as `_else_start`, the three REAL green-arm resolves
        fell outside it, and the pin reddened with "NO ledger-resolve entry point sits inside
        the green arm" — a false BLOCK whose diagnosis is false about the artifact (`bash -n`
        rc 0, and the edit is a runtime no-op). A reserved `else` can never be followed by
        `)`, so `(?!\s*\))` is sound; deleting it makes this row red.
        """
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        _inside = next(
            (j for j in range(_start + 1, _end) if "resolve_ledger" in lines[j]),
            None)
        assert _inside is not None, "the shipped arm has no `resolve_ledger` call to observe"
        mutant = [*lines[:_inside],
                  '  case "${VERDICT:-x}" in',
                  "    else ) : ;;",
                  "  esac",
                  *lines[_inside:]]
        inside, outside = _ledger_resolve_scan("\n".join(mutant))
        assert inside, (
            "a `case` pattern spelled `else )` inside the arm was read as the guard's "
            "NEGATIVE branch, so the arm's real resolves were classified OUTSIDE it: a false "
            f"BLOCK on an artifact `bash -n` accepts (inside={inside!r}, outside={outside!r})")

    def test_a_trailing_comment_continuation_hides_nothing(self):
        r"""⛔ A COMMENT ENDS AT THE PHYSICAL NEWLINE, SO A `\` INSIDE IT CONTINUES NOTHING
        (#15067 review round 35, P0/A — MEASURED, and it was a REGRESSION against main).

        The joiners recognised only a comment that STARTS a line (`lstrip().startswith("#")`),
        so a trailing `cmd # note \` joined the NEXT physical line into the comment text. Once
        both arm readers walked logical lines, that swallowed the guard's `else`:

            printf 'x=1 # note \<newline>echo NEXT\n' | bash   -> NEXT   (no join)
            printf 'echo A # n \<newline>fi\n'      | bash   -> `fi` is CODE

        Measured on the checked-in step with a 3-line insertion (`echo x # keep a note \` /
        `else` / substrate `resolve`), `bash -n` rc 0: `_green_arm_line_span` (48, 205),
        `_ledger_resolve_scan` `outside == []` — GREEN — while the RC=1 run's stub received
        `resolve --title t --why w`, and the whole suite passed at 161. On the SAME artifact
        the pre-round-34 module returned `outside = [(204, …)]` (RED), so the join LOST
        discriminating power in the pin whose docstring promises it sees a red-arm resolve
        whatever its spelling.

        ⛔ AND THE TWO NON-CONTINUATIONS ARE GRADED TOO, because `rstrip()` made them look like
        joins and refused a VALID artifact (a false BLOCK): `\<space>` ESCAPES the space and
        `\\` escapes the backslash, so neither continues — `printf 'echo x \ <newline>echo
        NEXT2\n' | bash` prints `x ` then `NEXT2`.
        """
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        _resolve = ("  bash .github/scripts/auto-file-issue.sh resolve --title t "
                    "--why w || true")
        # (1) the guard's `else` must not be swallowed by a trailing-comment continuation
        a1 = [*lines[:_end], "  echo x # keep a note \\", "  else", _resolve,
              *lines[_end:]]
        _, outside = _ledger_resolve_scan("\n".join(a1))
        assert outside, (
            "a substrate resolve in the guard's NEGATIVE branch read INSIDE because a "
            "trailing comment ending in `\\` joined the next line into the comment — bash "
            "ends the comment at the newline, so that `else` is real code and the resolve "
            "runs on a RED reading")
        # (2) an escaped backslash and a backslash-then-space are NOT continuations
        for extra in ("  echo x \\\\", "  echo x \\   "):
            probe = [*lines[:_end], extra, *lines[_end:]]
            try:
                _s2, _e2 = _green_arm_line_span(probe)
            except AssertionError as exc:
                raise AssertionError(
                    f"a NON-continuation ({extra!r}: bash joins neither) was treated as one, "
                    f"so a valid artifact was refused: {exc}") from exc
            assert _e2 == _end + 1, (
                f"a NON-continuation ({extra!r}) moved the arm's end: {_e2} against "
                f"{_end + 1}")

    def test_a_comment_is_a_comment_wherever_bash_starts_one(self):
        r"""⛔ EVERY READER JOINS WITH ONE RULE, AND `#` BEGINS A COMMENT AT A WORD START
        (#15067 review round 36, P1/A + P2/B — MEASURED, both halves each time).

        Two live fail-opens, both `bash -n` rc 0 with the RC=1 run's stub receiving
        `resolve --title t --why w`, `outside == []` (GREEN) and the whole suite green:

        1. The ENUMERATION reader (`_step_logical_lines`) kept the OLD continuation rule after
           the two arm readers were fixed, so a trailing `# note \` on an arm line merged the
           NEXT physical line into an arm-INTERIOR index. A `resolve` sitting after the
           guard's `fi` — which the green path never reaches, it `exit 0`s above — was then
           enumerated INSIDE the arm.
        2. `)` terminates a WORD, so `#` after it begins a comment: `bash -c '(echo hi)# x;
           echo AFTER'` prints `hi` and NOT `AFTER`. With `)` missing from the set,
           `  (echo x)# ; fi` was not blanked, and the `fi` INSIDE THE COMMENT was read as a
           CLOSER (its prefix ends `; `), so the arm's end landed on the comment line.

        ⛔ AND THE TWO NON-COMMENT `#` SPELLINGS ARE GRADED, because cutting at ANY `#`
        deletes real code: `${V#x}` must survive, and `$'…'` is ANSI-C quoting, which models
        its own escapes — treating it as a plain `'…'` span truncated
        `echo $'it\'s # not a comment'` and refused a VALID artifact with an
        UNMATCHED-QUOTE message (a false BLOCK, and a regression against the physical-line
        reader).
        """
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        _resolve = ("  bash .github/scripts/auto-file-issue.sh resolve --title t "
                    "--why w || true")
        # (1) a trailing-comment continuation must not swallow the next line
        a = list(lines)
        a[_end - 1] = a[_end - 1] + " # note \\"
        a[_end] = "fi; " + _resolve.strip()
        _, outside = _ledger_resolve_scan("\n".join(a))
        assert outside, (
            "a RED-READING resolve sharing the guard's `fi` line read INSIDE because a "
            "trailing `# note \\` joined the next line — bash ends a comment at the newline")
        # (2) a `fi` inside a `)`-then-`#` comment must not close the arm.
        # ⛔ THE INSERTION POINT IS DERIVED FROM THE ARM, NOT FROM A LITERAL (#15067 review
        # round 37, P2/B — MEASURED). The round-36 cut hard-coded `b[102]`, so inserting one
        # comment line anywhere above it silently turned this row into a DIFFERENT edit and
        # red the suite on a semantics-free change (`1 failed, 162 passed`, with a message
        # about a `)`-comment that the artifact did not contain).
        b = list(lines)
        _nested = [j for j in range(_start + 1, _end) if lines[j].strip() == "fi"]
        assert _nested, "the shipped arm has no nested `fi` — this row would grade nothing"
        b[_nested[0]] = "    fi && true"
        b.insert(_end + 1, _resolve)
        b.insert(_end + 2, "  (echo x)# ; fi")
        try:
            _s2, _e2 = _green_arm_line_span(b)
        except AssertionError:
            _e2 = None                      # refused: the fail-closed direction
        if _e2 is not None:
            assert _e2 == _end + 1, (
                f"a `fi` inside a COMMENT (after `)`, where bash starts one) was read as a "
                f"closer: arm's end {_e2}, guard's `fi` {_end + 1}")
        # ⛔ THE WORD-START SET IS ASSERTED DIRECTLY, because the artifact-level rows above
        # pass through paths that hide it (#15067 review round 36, P2/B — MEASURED: dropping
        # `)` from the set, or cutting at ANY `#`, left the suite green). `)` terminates a word
        # — bash starts a comment there — and `${V#…}` / `$'…'` are NOT comments at all.
        assert _bash_code_text("  (echo x)# ; fi") == "  (echo x)", (
            "a `#` after `)` was not blanked as a comment: bash starts one there "
            "(`bash -c '(echo hi)# x; echo AFTER'` prints `hi` and NOT `AFTER`)")
        assert _strip_trailing_comment("  (echo x)# ; fi") == "  (echo x)", (
            "the joiners do not agree with `_bash_code_text` about where `#` starts a "
            "comment after `)` — two grammars again")
        # ⛔ THE BLANKER TOO, AND THE PROPERTY THAT MATTERS IS THAT THE CLOSER SURVIVES
        # (#15067 review round 37, P2/A — MEASURED: cutting at ANY `#` left the suite green
        # and deleted a real closer). `${…}` content is blanked on purpose — it is a name and
        # a pattern — but the `; fi` AFTER it must stay readable.
        # ⛔ AND THE WORD-START RULE IS EXERCISED ON A SPELLING THE `${…}` BLANKING ABOVE
        # DOES NOT MAKE UNREACHABLE (#15067 review round 37, P2/A). `#` inside `${…}` is
        # blanked before this test can see it, so `foo#bar` is what actually grades "a `#`
        # mid-word is not a comment": cutting there deletes the `; fi` that closes a block.
        _blank = _bash_code_text("  echo foo#bar; fi")
        assert _blank is not None and _blank.rstrip().endswith("; fi"), (
            "a `#` inside `${…}` was cut as a COMMENT by the blanker, deleting the real "
            f"closer that follows it: {_blank!r}")
        _param = _bash_code_text("  echo ${V#x}; fi")
        assert _param is not None and "#" not in _param, (
            f"`${{…}}` content is not code and must be blanked: {_param!r}")
        assert _strip_trailing_comment("  echo ${V#x}; fi") == "  echo ${V#x}; fi", (
            "`#` inside `${…}` is not a comment — cutting there DELETES a real closer")
        assert _strip_trailing_comment("  echo $'it\\'s # not a comment'") == (
            "  echo $'it\\'s # not a comment'"), (
            "an ANSI-C `$'…'` span was cut at its `#`, so a valid line reached the reader "
            "with an unmatched quote")
        # (3) `${V#x}` and `$'…'` are not comments
        for _legal in ("  echo ${V#x}; :", "  echo $'it\\'s # not a comment'"):
            probe = [*lines[:100], _legal, *lines[100:]]
            try:
                _s3, _e3 = _green_arm_line_span(probe)
            except AssertionError as exc:
                raise AssertionError(
                    f"a legal `#` spelling ({_legal!r}) was cut as a comment and refused a "
                    f"valid artifact: {exc}") from exc
            assert _e3 == _end + 1, (
                f"a legal `#` spelling ({_legal!r}) moved the arm's end")

    def test_a_parameter_expansion_ends_where_bash_ends_it(self):
        r"""⛔ THE EXTENT IS BASH'S EXTENT, NOT A BRACE COUNT (#15067 review round 38, P1/A).

        The round-37 fix counted `{`/`}` blindly, which is wrong in BOTH directions — and
        both halves were demonstrated end-to-end with the RC=1 stub receiving `resolve` and
        the whole suite green (`164 passed`):

            : ${x:-a{b}; fi; : }        bash ends the expansion at the `}` after `b`, so `fi`
                                        IS a closer — a brace counter blanked it away (the
                                        arm WIDENED: the false PASS this pin refuses)
            : ${x:-$(echo }); fi; : }   bash ends it at the LAST `}` — a counter stopped at the
                                        `}` inside `$(…)` and SYNTHESISED a closer
            : ${x:-"}"}                 a quoted `}` does not end it
            : ${x:-${y:-}}              the nested expansion ends first

        Measured with `bash -c` as the primary source; each expectation below is what bash
        itself does with the line.
        """
        assert _bash_code_text("  : ${x:-a{b}; fi; : }") == "  :          ; fi; : }", (
            "bash ends `${…}` at the FIRST unmatched `}`: a bare `{` does not nest, so the "
            "`fi` after it is CODE and must stay readable")
        assert _bash_code_text("  : ${x:-$(echo }); fi; : }") == "  :                        ", (
            "a `}` inside `$(…)` does not end the expansion — bash ends it at the last `}`, "
            "so the `fi` is NOT code and must not be read as a closer")
        assert _bash_code_text('  : ${x:-"}"}') == "  :          ", (
            "a QUOTED `}` does not end the expansion")
        assert _bash_code_text("  : ${x:-${y:-}}") == "  :             ", (
            "the NESTED `${…}` ends first, then the outer one")
        assert _bash_code_text("  : ${x:-}") == "  :       ", "the plain spelling"
        assert _bash_code_text("  : ${x:-a\\}b}") == "  :           ", (
            "an ESCAPED `}` does not end the expansion")
        assert _bash_code_text("  : ${x:-$(printf '}')}") is not None, (
            "a QUOTED `}` inside `$(…)` is not the end — the line is readable, and claiming "
            "an unmatched quote here is a false diagnosis about a `bash -n`-clean line")
        assert _bash_code_text("  : ${x:-unclosed") is None, (
            "an expansion that never closes is UNREADABLE — refusing is the fail-closed "
            "direction, and the caller raises rather than guessing an extent")

    def test_a_bare_paren_in_an_expansion_does_not_widen_the_arm(self):
        r"""⛔ A BARE `(` IS A LITERAL, AND COUNTING IT AS NESTING HIDES THE GUARD'S `else`
        (#15067 review round 39, P0/A — MEASURED, end-to-end).

        `bash -c 'x=; echo "[${x:-a(b}]"'` prints `[a(b]`: bash ends the expansion at the `}`
        right after `b`. Treating `(` as a nesting construct made the extent run on to a
        LATER `)`, blanking real code — and when that code was the guard's `else`,
        `_guard_else_start` found no branch, every arm line read INSIDE, and a red-arm
        resolve was certified GREEN. The mutant is inserted just BELOW the guard line, so
        the `else` belongs to the guard's own `if`:

            if [ "${RC:-}" = "0" ]; then
              : ${x:-a(b} ; else case q in x) echo } ;; esac
              bash .github/scripts/auto-file-issue.sh resolve --title t --why ELSE-BRANCH

        ⛔ AND THE INSERTION POINT IS PART OF THE MEASUREMENT (#15067 review round 40,
        P1/B — MEASURED). The round-39 row inserted both lines AT the guard's own index, so
        they landed ABOVE `if …; then` — the resolve was then outside the arm BY POSITION and
        `assert outside` held no matter what the lexer did (pre-fix lexer: inside
        `[200, 201, 202]`, the resolve at 49 outside — a VACUOUS row), and the mutant was a
        script bash REJECTS (`bash -n` rc 2, `syntax error near unexpected token 'else'`), so
        it demonstrated no hazard at all. Measured one line below the guard: PRE-fix lexer →
        `inside == [50, 200, 201, 202]`, `outside == []` (the false PASS this row exists to
        refuse); at this head → `outside` holds 4 entries. The `bash -n` assertion below is
        what keeps a future construction error from being absorbed silently again.
        """
        assert _bash_code_text("  : ${x:-a(b}") == "  :          ", (
            "a bare `(` inside `${…}` does not nest — bash ends the expansion at the first "
            "unquoted `}`, so the text after it is CODE")
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        mutant = list(lines)
        mutant.insert(
            _start + 1,
            "          : ${x:-a(b} ; else case q in x) echo } ;; esac")
        mutant.insert(
            _start + 2,
            "          bash .github/scripts/auto-file-issue.sh resolve --title t --why "
            "ELSE-BRANCH || true")
        _parse = subprocess.run(["bash", "-n"], input="\n".join(mutant),
                                capture_output=True, text=True)
        assert _parse.returncode == 0, (
            "the mutant must be a script bash ACCEPTS — a construction bash rejects `else` "
            f"on demonstrates no hazard: {_parse.stderr.strip()}")
        _, outside = _ledger_resolve_scan("\n".join(mutant))
        assert outside, (
            "the expansion's extent over-ran bash's (a bare `(` counted as nesting), "
            f"swallowing the guard's `else`: {outside!r}")

    def test_a_case_argument_does_not_open_a_case_inside_a_substitution(self):
        r"""⛔ `case` IN ARGUMENT POSITION OPENS NOTHING (#15067 review round 40, P1/B —
        MEASURED). Round 39 opened a `case` after any of ` \t;(&|`, and a plain SPACE is in
        that set — so the word `case` as an ARGUMENT opened one bash never opens, and with no
        `esac` to close it every later `)` was suppressed, so the extent came back `None`:

            bash -c 'x=; echo "[${x:-$(echo case)}]"'                     -> [case]
            bash -c 'x=; echo "[${x:-$(grep -c case \"$f\")}]"'              -> []
            bash -c 'x=; echo "[${x:-$(echo case in)}]"'                  -> [case in]

        Refusing is fail-CLOSED (the caller raises), so this was never a false PASS — but the
        raise names an UNMATCHED QUOTE about a line whose quotes are balanced, which is the
        false DIAGNOSIS this file treats as a defect in its own right.

        ⛔ THE THIRD SHAPE IS THE ONE THAT GRADES THE COMMAND-POSITION GATE, and the first two
        do not (#15067 review round 40 — MEASURED, one neuter at a time). An unpaired argument
        `case` never reaches the `pattern` phase, so its later `)` is an ordinary closer even
        with the gate removed: neutering only `_cmd` left this row GREEN on the first two
        shapes. `$(echo case in)` is the shape the gate exists for — the `in` promotes the
        frame to `pattern` and the substitution's own `)` is then read as a pattern
        terminator. Measured: with the gate in place the extent is bash's for all four; with
        `_cmd` removed this row reddens on the `  : ${x:-$(echo case in)}` line — the FOURTH of
        the loop below, the third of the bash examples above.
        """
        for _line in ("  : ${x:-$(echo case)}",
                      '  : ${x:-$(grep -c case "$f")}',
                      "  : ${x:-$(printf '%s' case)}",
                      "  : ${x:-$(echo case in)}"):
            assert _parameter_expansion_end(_line, 4) == len(_line), (
                "an argument `case` opened a `case` construct, so every later `)` was "
                f"suppressed and bash's extent was refused: {_line!r}")
        # ⛔ THE `${…}`-WRAPPED FORM ABOVE CANNOT GRADE READABILITY — THIS ROW WAS VACUOUS
        # FOR EXACTLY THAT (#15098 review round 5, P2 — MEASURED). `_comment_start` skips a
        # `${…}` WHOLE, so `_bash_code_text` on a wrapped line never reaches the `case`
        # refusal: the `is not None` assertion that used to sit here could not fail, and
        # deleting the refusal left it passing. The UNWRAPPED spelling is the one that
        # reaches it, and `_comment_start`'s documented contract is to REFUSE rather than
        # model the pattern phases (`$(case q in x) …` makes the substitution's `)`
        # ambiguous) — so the contract is asserted instead of wished away.
        # ⛔ MEASURED COST, RECORDED RATHER THAN HIDDEN: all three shapes below are `bash -n`
        # rc 0 and the BASE reads them, so the refusal turns a readable line into the arm
        # reader's "cannot be read as code …" diagnosis. Narrowing the refusal to a
        # COMMAND-POSITION `case` would restore them, and it is DECLINED ON PURPOSE: that is
        # a second model of "where is command position" in a file that deleted
        # `_at_command_position` for precisely that reason, and the checked-in step has no
        # `case` inside `$( … )` (measured: 0 lines), so the cost lands on a shape the
        # artifact never uses. Fail-CLOSED, never a false PASS.
        for _unwrapped in ("  : $(echo case)", '  : $(grep -c case "$f")',
                           "  : $(echo case in)"):
            assert _bash_code_text(_unwrapped) is None, (
                "`case` inside a substitution is REFUSED by the documented contract, not "
                "guessed — a readable answer here would mean a second phase model: "
                f"{_unwrapped!r}")
        assert _bash_code_text("  : ${x:-$(echo case in)}") is not None, (
            "and the `${…}`-wrapped spelling IS readable — because the expansion is "
            "skipped whole, which is exactly why that assertion cannot stand in for the "
            "unwrapped one above")

    def test_a_pattern_group_inside_a_case_keeps_the_extent(self):
        r"""⛔ THE IDIOMATIC `(pattern)` SPELLING DOES NOT OPEN A PAREN GROUP IN `$(…)`, AND A
        `case`/`esac` WORD IN PATTERN POSITION IS A PATTERN (#15067 review round 40, P1/B;
        corrected in #15098 review round 2 against `bash -n` — MEASURED). `(` in a case
        PATTERN opens nothing and the trailing `)` is the pattern's terminator:

            bash -n  '$(case q in (x|y) echo ;; esac)'            -> rc 0
            bash -n  '$(case q in (esac) echo } ;; esac)'          -> rc 0
            bash -n  '$(case x in case) : ;; esac)'               -> rc 0 (a `case` WORD in
                                                                    pattern position is a PATTERN)
            bash -n  'case x in esac) echo hi ;; esac'            -> rc 2
            bash -n  'case x in a|esac) echo ;; esac'             -> rc 0

        ⛔ THE LAST TWO ARE WHY THE RULE IS NOT "an ungrouped `esac` always closes" (#15098
        review round 2, P2 — that rule was MEASURABLY FALSE on the `a|esac)` spelling). bash
        terminates the case only where a pattern LIST would START: `esac` as the FIRST
        alternative is refused (rc 2, because it closes the case and the `)` is then
        unexpected), while as a LATER alternative (`a|esac)`) or inside a group (`(esac)`)
        it is a literal pattern. The walk therefore counts the first alternative of each
        pattern list (`_first`), which also covers the `;;`/`;&` spelling that starts a new
        list, and reads an `esac` anywhere else as a pattern.

        The `}` in each case BODY is load-bearing: without it, an early close lands on bash's
        own closer and the shape recovers by accident, so deleting the mechanism would leave
        this row green (measured on the previous spelling of this row).
        """
        for _line in ("  : ${x:-$(case q in (x|y) echo ;; esac)}",
                      "  : ${x:-$(case q in (esac) echo } ;; esac)}",
                      "  : ${x:-$(case x in case) : ;; esac)}",
                      "  : ${x:-$(case q in a|case) echo } ;; esac)}",
                      "  : ${x:-$(case q in a|esac) echo } ;; esac)}",
                      "  : ${x:-$(case q in x) echo ;& case) echo } ;; esac)}"):
            assert _parameter_expansion_end(_line, 4) == len(_line), (
                "a pattern's `(`/`)`, or a `case`/`esac` word in pattern position, was read "
                f"as the substitution's own, so bash's extent was cut short: {_line!r}")
            assert _bash_code_text(_line) is not None, (
                f"a `bash -n`-clean line must be READABLE, not refused: {_line!r}")

    def test_a_reserved_word_that_opens_a_list_starts_a_command(self):
        r"""⛔ `case` AFTER `then`/`do` IS IN COMMAND POSITION (#15098 review round 2, P3 —
        MEASURED). The phase walk read command position from separators only, so the `case`
        after `then` opened nothing, its pattern's `)` was taken as the substitution's, and a
        `bash -n`-clean line was cut short:

            bash -n  '$(if :; then case q in x) echo } ;; esac; fi)'   -> rc 0, `[]`
            extent   41 at the previous head, 55 (bash's) now

        The reserved words that OPEN a command list put the next word in command position,
        which is the same list `_at_command_position` used before the phase walk replaced it.
        `!`/`{` are read at the CHARACTER level, `time`/`coproc` in the word list, and the
        last line above is the nested spelling the phase walk exists to survive: a `case` at
        the START OF A CASE BODY opens a real construct (`_context_depth` cannot answer that
        one — it sees an unpaired `case` and calls the prefix a pattern list).
        """
        for _line in ("  : ${x:-$(if :; then case q in x) echo } ;; esac; fi)}",
                      # ⛔ A BARE `do` HAS NO OPENER AND bash REFUSES IT (#15098 review round
                      # 5, P3 — MEASURED): `bash -n -c '… $(do case …) …'` is rc 127, so the
                      # `do` ENTRY was graded by a script bash rejects — a shape that
                      # demonstrates no hazard. ⛔ AND `while :; do` IS NOT A SUBSTITUTE: the
                      # `;` before `do` already set command position, so dropping `do` from
                      # the word list left the row GREEN (measured). The `)` of an
                      # ARITHMETIC `for` head is the shape that decides: it ends at `_cmd =
                      # False`, so `do` is the only word that can put `case` in command
                      # position — `bash -n` rc 0, and removing `do` reds this row.
                      "  : ${x:-$(for ((i=0;i<1;i++)) do case q in x) echo } ;; esac; done)}",
                      "  : ${x:-$( { case q in x) echo } ;; esac; } )}",
                      "  : ${v:-$(! case q in x) echo } ;; esac)}",
                      "  : ${v:-$(time case q in x) echo } ;; esac)}",
                      "  : ${v:-$(coproc case q in x) echo } ;; esac)}",
                      "  : ${v:-$(case q in x) case r in y) echo ;; esac ;; esac)}"):
            assert _parameter_expansion_end(_line, 4) == len(_line), (
                "a reserved word (`then`/`do`/`{`) did not put the next word in command "
                f"position, so the `case` after it opened nothing: {_line!r}")
            assert _bash_code_text(_line) is not None, (
                f"a `bash -n`-clean line must be READABLE, not refused: {_line!r}")
            _parse = subprocess.run(["bash", "-n", "-c", _line],
                                    capture_output=True, text=True)
            assert _parse.returncode == 0, (
                "the row must grade a shape bash ACCEPTS — a script bash rejects proves "
                f"nothing about command position: {_parse.stderr.strip()} :: {_line!r}")

    def test_a_comment_after_a_continuation_is_not_a_comment(self):
        r"""⛔ BASH JOINS BEFORE IT TOKENIZES, SO THE WORD STATE CROSSES THE JOIN (#15098
        review round 4, P0/A — MEASURED, end-to-end).

        Measured: `printf ': a\\\n#b ; echo MARK\n' | bash` prints `MARK` — the `#` is
        MID-WORD, because bash deleted the `\`+newline first. Stripping each physical piece
        independently saw a line starting with `#`, cut it, and the enumeration lost
        everything after it:

            : a\
            #b ; bash .github/scripts/auto-file-issue.sh resolve --title t --why REDARM

        gave `outside == []` GREEN, the RC=1 run's stub receiving `resolve --title t --why
        REDARM`, and the whole suite `174 passed`. `_continuation_piece` now carries the word
        state into the next piece and both joiners thread it.
        """
        _code, _cont, _state = _continuation_piece("          : a\\")
        assert (_cont, _state[0]) == (True, True), (
            "the piece continues AND ends inside a word — that state must reach the next one")
        assert _strip_trailing_comment("#b ; echo MARK", mid_word_before=True) == (
            "#b ; echo MARK"), "a `#` that CONTINUES a word is not a comment"
        assert _strip_trailing_comment("#b ; echo MARK") == "", (
            "at a real line start the same `#` IS a comment")
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        mutant = list(lines)
        mutant.insert(_end + 1, "  : a\\")
        mutant.insert(
            _end + 2,
            "#b ; bash .github/scripts/auto-file-issue.sh resolve --title t --why REDARM "
            "|| true")
        _, outside = _ledger_resolve_scan("\n".join(mutant))
        assert outside, (
            f"a red-arm resolve hidden behind a `#` that continues a word: {outside!r}")

    def test_the_carried_word_state_dies_at_the_end_of_a_logical_line(self):
        r"""⛔ A NEWLINE ENDS THE WORD, SO A COLUMN-0 `#` ON A FRESH LINE IS ALWAYS A COMMENT
        (#15098 review round 5, P0/A — MEASURED, end-to-end).

        `_mid` records that bash is inside a WORD, and that can only be true ACROSS a
        `\`+newline join — `printf ':\n# note \\\necho RAN\n' | bash` prints `RAN`, because
        the comment ends at the newline and its trailing `\` continues nothing. Both joiners
        carried the state past the flush anyway, so after ANY line ending in a word the next
        line's leading `#` read as MID-WORD and was not cut:

            fi
            # note \
            bash .github/scripts/auto-file-issue.sh resolve --title t --why COMMENT-CONT || true

        `bash -n` is rc 0 on that mutant, the joined logical line STARTS with `#`, and
        `_ledger_resolve_scan` skips such a line whole — BEFORE the fix below, that gave
        `outside == []` GREEN while the base reported
        `[(204, '… resolve --title t --why COMMENT-CONT || true')]`: a REAL red-arm resolve
        certified GREEN (review round 5, P0/A — measured then), and `_step_logical_lines`
        joined the comment ONTO the resolve line where the base keeps the two separate.
        ⛔ AT THIS HEAD THAT READING NO LONGER REPRODUCES (#15098 review round 15, P2 —
        MEASURED): the same mutant now yields
        `outside = [(204, '… resolve --title t --why COMMENT-CONT || true')]` — the red-arm
        resolve IS found — and `_step_logical_lines(["fi", "# note \\", "echo NEXT"])`
        returns `fi`, `''`, `echo NEXT`, so nothing is joined. The paragraph above is the
        HISTORY of the defect this row grades, not a claim about the current code; the
        assertion 30 lines below is the current behaviour.
        """
        # The state IS real across a join: the piece before it ends inside a word.
        _code, _cont, _state = _continuation_piece("          : a\\")
        assert (_cont, _state[0]) == (True, True), (
            "a `\\` join leaves bash inside a word — that state is real and must cross it")
        # …and it must NOT survive the flush that ENDS the logical line.
        assert [t for _i, t in _step_logical_lines(["fi", "# note \\", "echo NEXT"])] == [
            "fi", "", "echo NEXT"], (
            "the word state leaked past the end of a logical line, so a column-0 comment "
            "was read as mid-word and swallowed the next physical line")
        assert [t for _f, _l, t, _s in _step_logical_spans(
            ["fi", "# note \\", "echo NEXT"])] == ["fi", "", "echo NEXT"], (
            "the same leak blanks the arm/else walk's joined text, which starts with `#`")

        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        mutant = list(lines)
        mutant.insert(_end + 1, "# note \\")
        mutant.insert(
            _end + 2,
            "bash .github/scripts/auto-file-issue.sh resolve --title t --why COMMENT-CONT "
            "|| true")
        _parse = subprocess.run(["bash", "-n"], input="\n".join(mutant),
                                capture_output=True, text=True)
        assert _parse.returncode == 0, (
            "the mutant must be a script bash ACCEPTS — a construction bash rejects "
            f"demonstrates no hazard: {_parse.stderr.strip()}")
        _, outside = _ledger_resolve_scan("\n".join(mutant))
        assert outside, (
            "a red-arm resolve hidden behind a `#` that is NOT mid-word (it is at the "
            f"start of a fresh physical line, so bash ends the comment there): {outside!r}")

    def test_a_nested_expansion_inside_a_substitution_is_skipped_whole(self):
        r"""⛔ A `${…}` INSIDE `$( … )` IS NOT CODE EITHER, SO A `)` IN IT CLOSES NOTHING
        (#15098 review round 5, P2 — MEASURED).

        The `${…}` skip in the `$(…)` walk shipped with NO row that reaches it: deleting the
        branch left the whole suite `177 passed`, and the extent it protects is
        false-PASS-capable in the measured direction — `: ${x:-$(echo ${y:-)})}` is
        `bash -n` rc 0 and ends at 25 (bash's extent), while the neutered walk ends at 23 and
        reads the tail `)}` as CODE.

        This file forbids keeping a mechanism no assertion can falsify, so the row exists.
        """
        for _line in ("  : ${x:-$(echo ${y:-)})}",
                      "  : ${x:-$(case q in x) echo ${y:-)} ;; esac)}"):
            _parse = subprocess.run(["bash", "-n", "-c", _line],
                                    capture_output=True, text=True)
            assert _parse.returncode == 0, (
                f"the row must be `bash -n`-clean: {_parse.stderr.strip()} :: {_line!r}")
            assert _parameter_expansion_end(_line, 4) == len(_line), (
                "a `)` inside a NESTED `${…}` was read as the substitution's own closer, so "
                f"the extent was cut short and the tail read as code: {_line!r}")

    def test_a_process_substitution_and_an_array_assignment_continue_the_word(self):
        r"""⛔ ONLY `$( … )` WAS TAUGHT THAT ITS `)` CONTINUES THE WORD (#15098 review round 5
        / #15067 review round 42, P0/A — MEASURED, end-to-end).

        Measured with `bash -c` as the oracle:

            cat <(true)# ; echo HIT   -> `cat: /dev/fd/63#: No such file or directory` + HIT
            arr=(a b)# ; echo HIT     -> HIT
            (echo hi)# x; echo AFTER  -> prints `hi` only: a BARE subshell's `)` IS a boundary

        So `)` continues the word after a PROCESS substitution and an ARRAY assignment as
        well. Each of these red-arm mutants gave `outside == []` GREEN, the RC=1 run's stub
        receiving `resolve --title t --why REDARM`, and the whole suite `177 passed`:

            : <(true)# ; bash …/auto-file-issue.sh resolve --title t --why REDARM
            arr=(a b)# ; bash …/auto-file-issue.sh resolve --title t --why REDARM
            declare -a arr=(a b)# ; bash …/auto-file-issue.sh resolve --title t --why REDARM
        """
        assert _strip_trailing_comment("  : <(true)# ; resolve") == "  : <(true)# ; resolve", (
            "a `#` after a PROCESS substitution's `)` is mid-word")
        assert _strip_trailing_comment("  arr=(a b)# ; resolve") == "  arr=(a b)# ; resolve", (
            "a `#` after an ARRAY assignment's `)` is mid-word")
        # ⛔ THE APPEND FORM AND THE SUBSCRIPT FORM TOO (#15067 review round 43, P0/A —
        # MEASURED, end-to-end: `arr+=(a)#` and `x[0]=(a)#` were CUT, giving `outside == []`
        # GREEN with the RC=1 stub receiving the resolve and `179 passed`).
        for _line in ("  arr+=(a)# ; resolve", "  arr[0]+=(a)# ; resolve",
                      "  arr[$k]+=(a)# ; resolve", "  declare -A m+=([k]=v)# ; resolve",
                      "  local -a q+=(a)# ; resolve", "  x[0]=(a b)# ; resolve",
                      "  : >(true)# ; resolve"):
            assert _strip_trailing_comment(_line) == _line, (
                f"a `#` after this `)` is mid-word: {_line!r}")
        assert _strip_trailing_comment("  ((i++))# ; resolve") == "  ((i++))", (
            "an ARITHMETIC COMMAND's `))` is a boundary: bash starts a comment there")
        assert _strip_trailing_comment("  (echo hi)# x; echo AFTER") == "  (echo hi)", (
            "a BARE subshell's `)` is a word boundary — the `#` IS a comment")
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        for _line in ("  : <(true)# ; bash .github/scripts/auto-file-issue.sh resolve "
                      "--title t --why REDARM",
                      "  arr=(a b)# ; bash .github/scripts/auto-file-issue.sh resolve "
                      "--title t --why REDARM"):
            mutant = list(lines)
            mutant.insert(_end + 1, _line)
            _, outside = _ledger_resolve_scan("\n".join(mutant))
            assert outside, f"a red-arm resolve hidden behind this `#`: {_line!r}"

    def test_a_plain_newline_ends_the_word_a_continuation_does_not(self):
        r"""⛔ ONLY `\`+NEWLINE JOINS — A BARE NEWLINE IS A SEPARATOR (#15098 review round 5
        / #15067 review round 42, P0/A — MEASURED, end-to-end).

        The word state carried across a `\` join must NOT be carried across a plain newline.
        Re-threading it on every line made a column-0 comment that ends in `\` continue a
        word that had already ended, so the comment was kept as code and the next line's
        resolve was read as arm code:

            # reporting the red arm \
            bash .github/scripts/auto-file-issue.sh resolve --title t --why REDARM

        `outside == []` GREEN, the RC=1 stub receiving the resolve, `177 passed`. The
        DISCRIMINATING controls are in the same edit: the identical comment INDENTED is
        caught, and so is the same comment after a line ending in `;` — only the column-0
        spelling with the carried state was invisible.
        """
        assert _strip_trailing_comment("#b ; echo MARK", mid_word_before=True) == (
            "#b ; echo MARK")
        assert _strip_trailing_comment("#b ; echo MARK", mid_word_before=False) == ""

        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        mutant = list(lines)
        mutant.insert(_end + 1, "# reporting the red arm \\")
        mutant.insert(
            _end + 2,
            "bash .github/scripts/auto-file-issue.sh resolve --title t --why REDARM")
        _, outside = _ledger_resolve_scan("\n".join(mutant))
        assert outside, (
            f"a red-arm resolve hidden behind a column-0 comment: {outside!r}")
        # …and the state must be the text BEFORE the removed backslash (P3/B, measured:
        # `: a \` joins to `: a ` — a boundary — so the next piece's `#` IS a comment).
        # ⛔ AND THE STATE IS LEXED, NOT READ OFF THE LAST CHARACTER (#15067 review round 43,
        # P0/A — MEASURED: `body[-1]` reported a boundary for BOTH of these, so the following
        # `#` was cut and a red-arm resolve vanished — `outside == []`, stub resolving,
        # `179 passed`).
        assert _continuation_piece("  : a\\ \\")[2][0] is True, (
            "an escaped space is a QUOTED space: the word continues")
        # ⛔ AND THE CARRY CROSSES A PIECE THAT CONTRIBUTES NO TEXT (#15067 review round 44,
        # P1/A — MEASURED, end-to-end). Re-lexing such a piece from `mid = False` DISCARDED
        # the incoming state, so `: a\` / `\` / `#x ; … resolve …` joined to `: a` alone —
        # `outside == []` GREEN, the RC=1 run's stub receiving `resolve --title t --why
        # REDARM`, and `181 passed`.
        # ⛔ THE `(`-KIND STACK CROSSES THE JOIN TOO (#15067 review round 45, P0/A —
        # MEASURED, end-to-end). The `)` that continues the word may be on a LATER physical
        # line than the `(` that opened it; a line-local stack sees `)` ALONE, calls it a
        # bare subshell, and cuts the `#` that follows — while bash glues it to the word:
        #     : $(echo \   /   )#tag ; … resolve …     -> joined text `  : $(echo )` ONLY
        #     arr+=\      /   (a b)#tag ; … resolve …  -> CUT
        #     cat <(true\  /   )#tag ; … resolve …      -> CUT
        # Each gave `outside == []` GREEN, the RC=1 run's substrate resolving, `181 passed`.
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        for _first, _second in (("  : $(echo \\", ")#tag ; "),
                                ("  arr+=\\", "(a b)#tag ; "),
                                ("  : cat <(true\\", ")#tag ; ")):
            mutant = list(lines)
            mutant.insert(_end + 1, _first)
            mutant.insert(
                _end + 2,
                _second
                + "bash .github/scripts/auto-file-issue.sh resolve --title t --why REDARM")
            _joined = _step_logical_lines(mutant)
            assert any("#tag" in _t for _s, _t in _joined), (
                f"the `#` a substitution's `)` continues was cut as a comment: {_joined!r}")
            _, outside = _ledger_resolve_scan("\n".join(mutant))
            assert outside, f"a red-arm resolve lost behind a split `)` — {_first!r}"

        assert _continuation_piece("\\", True)[2][0] is True, (
            "a bare continuation backslash contributes no text: the word state must be "
            "CARRIED, not reset")
        assert _continuation_piece("# comment\\", True)[2][0] is True, (
            "a comment piece inside a word-join contributes no text either")
        _joined = _step_logical_lines((": a\\", "\\", "#x ; resolve --title t"))
        assert len(_joined) == 1 and "resolve --title t" in _joined[0][1], (
            f"the joined logical line lost the resolve: {_joined!r}")
        assert _continuation_piece('  echo "a \\')[2][0] is True, (
            "the piece ends INSIDE an open quote: the word continues")
        assert _continuation_piece("  : a \\")[2][0] is False, (
            "the backslash-space leaves a boundary, so the word has ENDED")
        # ⛔ AND AN OPEN `$(` IS A BOUNDARY TOO — THE STACK CROSSES THE JOIN, NOT A CLAIMED
        # WORD (#15098 review round 9, P2 — MEASURED against `bash`). The carry was
        # `_after[0] or bool(_after[1])`, so ANY open `(` made the next piece start
        # mid-word. Measured with `bash` as the oracle:
        #     `printf ': $( \` + newline + `# c` + newline + `)` + newline + `echo OK` | bash`
        #     -> prints `OK`, and nothing else
        # (had `# c` been code, bash would have tried to run a command named `#`), so the
        # continuation piece's leading `#` is a COMMENT — and a `resolve` written on it is
        # comment text. The OR kept it as code on the enumeration path; a wrong diagnosis
        # about a `bash -n` rc 0 line, and unfalsifiable while welded to the stack carry.
        _piece, _cont, _state = _continuation_piece("  : $( \\")
        assert _cont is True, "the trailing backslash continues the line"
        assert _state[0] is False, (
            "an open `$(` with nothing after it is a word BOUNDARY: the `(`-kind stack is "
            "what crosses the join, not a claimed word")
        assert _strip_trailing_comment("# c", _state) == "", (
            "the leading `#` of the continuation line is a comment")
        _joined_comment = _step_logical_lines(["  : $( \\", "# resolve_ledger --title t"])
        assert len(_joined_comment) == 1 and "resolve_ledger" not in _joined_comment[0][1], (
            "a `resolve` in a comment after an open `$(` was read as code: "
            f"{_joined_comment!r}")
        # ⛔ AND THE JOINER MUST THREAD IT (#15067 review round 42, P2/B — MEASURED: passing
        # `False` here left the suite green while the `: a\` + `#b ; else` shape flipped to
        # `outside == []`). The word continues onto the next piece, so its content is CODE.
        _spans = _step_logical_spans(["  : a\\", "#b ; else"])
        assert len(_spans) == 1 and "#b ; else" in _spans[0][2], (
            f"the joined logical line lost the piece a `\\` continues into: {_spans!r}")


    def test_a_case_inside_a_substitution_is_refused_not_guessed(self):
        r"""⛔ A `case` INSIDE `$( … )` MAKES THE `)` AMBIGUOUS — REFUSE (#15098 review round
        4, P0/A — MEASURED, end-to-end).

        Measured: `bash -c ': $(case q in x) echo ;; esac)#tag ; echo MARK'` prints `MARK` —
        the `)` at `x)` terminates a PATTERN, so the `)` after `esac` is the substitution's
        and the `#` after it is MID-WORD. A paren counter pops at `x)`, finds an empty stack
        at `esac)`, calls the `#` a comment and cuts:

            : $(case q in x) echo ;; esac)#tag ; bash …/auto-file-issue.sh resolve --title t --why REDARM

        gave `outside == []` GREEN, the RC=1 stub receiving the resolve, and `174 passed`.
        `_parameter_expansion_end` models those phases for the EXTENT question; rather than
        run two phase machines that can drift, the comment scanner REFUSES the line: the arm
        reader raises and the enumeration keeps the whole line — both fail closed. The
        checked-in step has no `case` inside `$( … )` (measured: 0 lines).
        """
        _line = "  : $(case q in x) echo ;; esac)#tag ; echo MARK"
        # ⛔ `case` IS MATCHED AS A WORD, NOT AS A SUBSTRING (#15067 review round 44, P3/B —
        # MEASURED: dropping `not mid` made these three REFUSED, and no row noticed).
        for _ok in (": $(1case) #zz ; echo HIT", ": $(x=case) #zz", ": $(=case) #zz"):
            assert _comment_start(_ok)[0] is True, (
                f"a `case` inside a longer WORD is not a `case` keyword: {_ok!r}")
        assert _comment_start(_line) == (False, None), (
            "a `case` inside a substitution must be refused, not counted")
        assert _bash_code_text(_line) is None, (
            "the arm reader must fail closed on it, never guess a comment cut")
        assert _strip_trailing_comment(_line) == _line, (
            "the enumeration keeps the whole line: extra needles can only RED it")
        assert _strip_trailing_comment("  : $(true)#note ; resolve") == (
            "  : $(true)#note ; resolve"), (
            "a substitution WITHOUT `case` is decided exactly, not refused")
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        mutant = list(lines)
        mutant.insert(
            _end + 1,
            "  : $(case q in x) echo ;; esac)#tag ; bash .github/scripts/auto-file-issue.sh "
            "resolve --title t --why REDARM")
        _, outside = _ledger_resolve_scan("\n".join(mutant))
        assert outside, (
            f"a red-arm resolve hidden behind a `#` after a `case` substitution: {outside!r}")

    def test_a_hash_after_a_substitution_is_not_a_comment(self):
        r"""⛔ `)` CLOSES A WORD WHEN IT CLOSES A SUBSTITUTION (#15098 review round 4 /
        #15067 review round 40, P0/A — MEASURED, end-to-end).

        bash's rule is WORD start, and a `$( … )`/`$(( … ))` closing paren CONTINUES the
        word, so a `#` right after it is not a comment — while a `)` closing a BARE subshell
        is an operator, and a `#` after THAT is a comment. Measured with `bash -c`:

            (echo hi)# x; echo AFTER         -> prints `hi` only  (`#` IS a comment)
            $(true)#note ; echo AFTER        -> `#note: command not found`, then AFTER
            echo $((1 << 2))#c ; echo AFTER  -> prints `4#c`       (`#` is mid-word)

        The stripper cut at that `#` in all of them, and it runs BEFORE `_bash_code_text` on
        the enumeration path, so a red-arm line carrying
        `: $(true)#note ; bash …/auto-file-issue.sh resolve --title injected --why REDARM`
        reached `_ledger_resolve_scan` with the resolve GONE — `outside == []` GREEN, the
        RC=1 run's stub receiving it, whole suite `171 passed`.
        """
        for _line in ("  : $(true)#note ; resolve",
                      "  : $((1+2))#note ; resolve",
                      "  : $((1 << 2))#c ; resolve",
                      "  x=$((1 << 2))#c ; fi"):
            assert _strip_trailing_comment(_line) == _line, (
                "a `#` right after a substitution's `)` is MID-WORD — cutting there "
                f"deletes the code that follows it: {_line!r}")
        assert _strip_trailing_comment("(echo hi)# x; echo AFTER") == "(echo hi)", (
            "a `#` after a BARE subshell's `)` IS a comment")
        assert _strip_trailing_comment("  f() { :; }#c") == "  f() { :; }#c", (
            "a `#` after a function body's `}` is mid-word")
        # ⛔ EVERY WAY A WORD CAN CONTINUE IS LOAD-BEARING AND WAS UNGRADED (#15067 review
        # round 42, P2/B — MEASURED: flipping any of these to `mid = False` left the suite
        # green AND turned a caught red-arm resolve into `outside == []`).
        for _line in ('  : "a"# ; resolve', "  : `true`# ; resolve",
                      "  : ${x:-v}# ; resolve", "  : ${x}# ; resolve"):
            assert _strip_trailing_comment(_line) == _line, (
                f"the word continues across this span, so the `#` is not a comment: {_line!r}")
        assert _strip_trailing_comment("  echo $((1+2)) # c") == "  echo $((1+2)) ", (
            "after a SPACE the `#` is a comment again")
        # ⛔ AN ESCAPE IS PART OF THE WORD TOO (#15067 review round 41, P2/B — MEASURED: the
        # assignment was graded by no row, and deleting it flips six shapes to a cut).
        # `bash -c ': \;#tag ; echo MARK'` prints MARK.
        assert _strip_trailing_comment("  : \\;#tag ; echo MARK") == (
            "  : \\;#tag ; echo MARK"), "an escaped `;` does not end the word"
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        mutant = list(lines)
        _target = next(
            j for j in range(_end + 1, len(mutant)) if 'body="$(mktemp)"' in mutant[j])
        mutant[_target] += (
            "; : $(true)#note ; bash .github/scripts/auto-file-issue.sh resolve "
            "--title injected --why REDARM")
        _, outside = _ledger_resolve_scan("\n".join(mutant))
        assert outside, (
            f"a red-arm resolve hidden behind a `#` after `$(…)`: {outside!r}")

    def test_a_hash_inside_a_parameter_expansion_is_not_a_comment(self):
        r"""⛔ THE TWO LEXERS MUST AGREE ABOUT `${…}`, AND THEY DID NOT (#15067 review round
        39, P1/A — MEASURED, end-to-end).

        `bash -c 'x=; echo "[${x:- # hi}]"'` prints `[ # hi]` — a `#` inside `${…}` does not
        begin a comment. `_strip_trailing_comment` cut at it anyway, and it runs BEFORE
        `_bash_code_text` on the enumeration path, so this one red-arm line lost the resolve
        before the scan ever saw it:

            : ${x:- # } ; bash .github/scripts/auto-file-issue.sh resolve --title t --why REDARM

        Measured: `outside == []` GREEN, the RC=1 stub receiving
        `resolve --title t --why REDARM`, and `test_no_ledger_resolve_is_reachable_from_a_red_
        reading` PASSING on that artifact (the only red was an unrelated row).
        """
        _line = "  : ${x:- # } ; resolve --title t"
        assert _strip_trailing_comment(_line) == _line, (
            "a `#` inside `${…}` is not a comment — cutting there DELETES the code after it")
        assert _strip_trailing_comment("  : ${x:- # } ; fi") == "  : ${x:- # } ; fi"
        assert _strip_trailing_comment("# } ;resolve") == "", (
            "a `#` at a word start is still a comment")
        assert _strip_trailing_comment("  echo a # b } ; resolve") == "  echo a ", (
            "an UNQUOTED `#` after a word is still a comment, `}` or not")
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        mutant = list(lines)
        mutant.insert(
            _end + 1,
            "          : ${x:- # } ; bash .github/scripts/auto-file-issue.sh resolve "
            "--title t --why REDARM")
        _, outside = _ledger_resolve_scan("\n".join(mutant))
        assert outside, (
            f"a red-arm resolve hidden behind a `#` inside `${{…}}`: {outside!r}")

    def test_a_nested_substitution_inside_an_expansion_opens_a_level(self):
        r"""⛔ A `$(` INSIDE A `${…}` IS A REAL SUBSTITUTION AND OPENS A LEVEL — UNGRADED
        UNTIL NOW (#15067 review round 40, P2/B — MEASURED).

        Removing `_depth += 1` from the `(` branch left the whole suite green (`171 passed`)
        while changing the answer on a `bash -n`-clean line: `}` inside the nested
        substitution was then read as the outer expansion's closer.
        """
        _line = "  : ${x:-$(echo } $(y) })}"
        _out = _bash_code_text(_line)
        assert _out is not None and _out == "  :" + " " * (len(_line) - 3), (
            "the nested `$(y)` did not open a level, so a `}` inside it was taken as the "
            f"expansion's closer: {_out!r}")

    def test_an_ansi_c_quote_inside_a_comment_cut_survives(self):
        r"""⛔ `$'…'` BACKSLASH ESCAPING IN THE BLANKER WAS UNGRADED (#15067 review round 40,
        P2/B — MEASURED).

        Removing the `ansi` escape from `_bash_code_text` left the suite green while
        truncating `  echo $'a\' # b' ; fi` at the `#`, deleting the closer — and the arm
        reader then raised "has no closing `fi` THIS SCAN CAN READ".
        """
        _line = "  echo $'a\\' # b' ; fi"
        _out = _bash_code_text(_line)
        assert _out is not None and _out.rstrip().endswith("; fi"), (
            f"the ANSI-C quote ended early and the `#` cut the closer: {_out!r}")
        assert _bash_code_text("  echo 'a # b' ; fi") is not None

    def test_a_case_pattern_inside_a_substitution_keeps_the_extent(self):
        r"""⛔ `)` IN A `case` PATTERN DOES NOT CLOSE `$( … )` (#15067 review round 39).

        `$(case q in x) echo ;; esac)` is accepted by `bash -n`. A flat paren count ends the
        substitution at that `)`, so the computed extent is SHORTER than bash's and the tail
        of the expansion is read as code — the direction that can synthesise a closer. The
        expectation below is the whole expansion blanked.
        """
        # ⛔ `$((` INSIDE A PATTERN OPENS TWO LEVELS (#15067 review round 41, P2/B;
        # corrected and GRADED in #15098 review round 10 — MEASURED). The `$(`-in-pattern
        # branch clears the two characters and the generic `(` handler opens the second level,
        # so `$((…))` is read correctly; the `$((`-specific branch below it is what keeps
        # `_cmd` FALSE inside the arithmetic, and that is load-bearing when the arithmetic
        # holds a reserved word. Both are now graded by
        # `test_an_arithmetic_pattern_inside_a_case_keeps_the_extent` — an earlier form of
        # this comment called the `$((` branch "ungraded, and load-bearing", which was the
        # right verdict for the wrong reason: ungraded it was, and the row that grades it did
        # not exist until round 10.
        _arith = "  : ${x:-$(case q in $((1+1))) echo } ;; esac)}"
        assert _parameter_expansion_end(_arith, 4) == _arith.rindex("}") + 1, (
            "`$((` in a pattern opens two levels; a flat count ends at its first `)`")
        _pat = "  : ${x:-$(case q in $(x)) echo } ;; esac)}"
        assert _parameter_expansion_end(_pat, 4) == _pat.rindex("}") + 1, (
            "a `$(` used AS A PATTERN is a real substitution: bash ends the expansion at "
            "the last `}`, not at the `)` of `$(x)`")
        _line = "  : ${x:-$(case q in x) echo } ;; esac)} ; :"
        assert _parameter_expansion_end(_line, 4) == _line.rindex("}") + 1, (
            "the `)` inside the `case` pattern ended the substitution early, so the `}` in "
            "the case BODY was taken as the expansion's closer")
        _out = _bash_code_text(_line)
        assert _out is not None and len(_out) == len(_line), (
            "blanking preserves length so a message can name the physical line")
        assert _out.startswith("  :") and _out.endswith(" ; :") and not _out[3:-4].strip(), (
            f"the whole expansion must be blanked, including a brace in the case body: {_out!r}")

    def test_an_arithmetic_pattern_inside_a_case_keeps_the_extent(self):
        r"""⛔ `$(( … ))` AS A `case` PATTERN IS A REAL SUBSTITUTION, AND ITS ROW WAS MISSING
        (#15098 review round 4, the `$((` half of P1/B — MEASURED, and it SHIPPED UNGRADED).

        `$((1+2))` in pattern position is an ARITHMETIC EXPANSION, not a literal group — bash
        matches it as `3`. A bare `(` opens nothing there (the pattern-group rule); a `$(` opens
        one level and the generic `(` handler opens the second, so a `$((` takes TWO and both
        are taken back on `))`. The `$( … )`-AS-PATTERN shapes below are carried by the
        `$(`-in-pattern branch — deleting it turns `$(x)` into **33 against bash's 43** and
        reds three rows — and the dedicated `$((`-in-pattern branch is load-bearing on a
        RESERVED WORD inside the arithmetic: with it deleted the extent of

            : ${x:-$(case q in $((case))) echo } ;; esac)}

        comes back **`None`** — a REFUSAL: round 12's `_pat_sub` guard catches the frame first,
        so deleting this branch alone fails CLOSED. The under-blank it prevents is visible only
        with that guard ALSO disabled, and then it is **38 against bash's 48** (`40 vs 50` on
        the `|y` spelling), with the tail ` ;; esac)}` readable as CODE — the fail-OPEN direction,
        which can synthesise a closer the guard does not have. Mechanism, measured: the `$((`
        branch skips the pair WITHOUT touching `_cmd`, so a reserved word inside the arithmetic
        stays an operand; the sibling path sets `_cmd = True`, opens a case frame bash never
        opens, and the fifth `)` then terminates the substitution early.

        ⛔ THAT BRANCH SHIPPED WITH NO ROW (`185 passed` with it disabled — measured in review
        round 10), which is what let an earlier form of this docstring claim a counterfactual
        (`37 against bash's 47`) that is FALSE for this branch: `47` is what an extent of the
        first line measures with only this branch disabled, and the `37` appears only when
        BOTH pattern branches are deleted. The `$((case))` shapes below are the missing
        assertion: deleting this branch now reds THIS row (measured: `1 failed, 184 passed`).
        Each line's premise is anchored to `bash -n` rather than to this file, so the row is
        graded against the vendor.
        """
        for _line in ("  : ${x:-$(case q in $((1+2))) echo } ;; esac)}",
                      "  : ${x:-$(case q in $((1+2))|y) echo } ;; esac)}",
                      "  : ${x:-$(case q in $(x)$(y)) echo } ;; esac)}",
                      "  : ${x:-$(case q in (a|$(x)) echo } ;; esac)}",
                      # ⛔ AN ARITHMETIC THAT CARRIES ITS OWN PAREN (#15098 review round 7,
                      # P2 — MEASURED): the row above graded only the FLAT `$((1+2))`
                      # spelling, and that half of the surface is what hid the pattern-group
                      # bug — the inner `(` of `$(((1+2)))` was swallowed as a literal
                      # `(pattern)` group and the extent came back short. bash ends this line
                      # at the LAST `}` (len), which is what the assertion below demands.
                      "  : ${x:-$(case q in $(((1+2)))) echo } ;; esac)}",
                      # ⛔ A RESERVED WORD INSIDE THE ARITHMETIC (#15098 review round 10,
                      # P1 — MEASURED: `185 passed` with the `$((`-in-pattern branch disabled,
                      # so that branch was ungraded). WITH it, `$((case))` in pattern position
                      # keeps bash's extent; without it `_cmd` becomes True inside the
                      # arithmetic and the reserved word opens a case frame bash never opens,
                      # so the shape is REFUSED by round 12's `_pat_sub` guard (and, with that
                      # guard ALSO disabled, the extent is cut at the fifth `)` — 38 against
                      # bash's 48).
                      "  : ${x:-$(case q in $((case))) echo } ;; esac)}",
                      "  : ${x:-$(case q in $((case))|y) echo } ;; esac)}",
                      "  : ${x:-$(case esac in $((case))|y) echo } ;; esac)}"):
            _parse = subprocess.run(["bash", "-n", "-c", _line],
                                    capture_output=True, text=True)
            assert _parse.returncode == 0, (
                "this row's premise is that bash ACCEPTS the line — a shape bash rejects "
                f"demonstrates no hazard: {_line!r} {_parse.stderr.strip()}")
            assert _parameter_expansion_end(_line, 4) == len(_line), (
                "a `$((…))`/`$(…)` used as a `case` PATTERN was read as a literal group, so "
                "its `)` terminated the pattern list and the extent was cut short, leaving "
                f"the expansion's tail readable as code: {_line!r}")
            assert _bash_code_text(_line) is not None, (
                f"a `bash -n`-clean line must be READABLE, not refused: {_line!r}")

    def test_the_unmodelled_nested_case_in_a_pattern_substitution_refuses(self):
        r"""⛔ DECLARED UNMODELLED: a `case` NESTED INSIDE a pattern substitution is REFUSED.

        `_pat_sub` is a COUNT, so when a `case` opens inside a `$(` that is itself inside
        pattern position, the walk cannot tell which case frame a later `(` belongs to. The
        guard on the pattern-group rule therefore gives such a `(` a `_depth` level it should
        not give it, its `)` is taken back by `_pat_sub` instead of terminating the pattern
        list, and the extent resolves to `None` — a REFUSAL.

        ⛔ THE REFUSAL IS NOW EXPLICIT AT THE `case` OPENER, NOT A COUNT COLLISION (#15098
        review round 12, P2 — MEASURED). Two of the three shapes below resolved to `None` only
        because the counts happened to collide; the third did not, and it came back **54
        against bash's 72**, leaving `;; esac) ; fi ; }` READABLE AS CODE — a SYNTHESISED `fi`
        closer, the fail-OPEN direction this module exists to prevent (`#2140`). The walk now
        returns `None` where such a frame opens, so the class is fail-closed by construction
        rather than by arithmetic luck, and that shape is graded below.

        ⛔ THIS ROW ASSERTS THE REFUSAL, NOT CORRECTNESS (#15098 review round 7, second
        pass). It is here so the limit is GRADED: the change that introduced it fixed 201
        shapes in a 1,035-line corpus of `bash -n`-clean lines and regressed these 8, all to
        `None`. Asserting `None` is honest only because the direction is fail-closed — the
        caller refuses rather than certifying a wrong extent — and because the shapes are
        unreachable in this repo's artifact (no `.github/scripts/` file carries a
        `${\u2026$(case \u2026)}` construct at all, measured).

        If per-level case depth is ever modelled, this row must be REPLACED by the extent
        assertions, not deleted: deleting it is how an ungraded mechanism returns.
        """
        for _line in (
            "  : ${x:-$(case q in $((($(case r in (a) : ;; esac))))) a=$(b) ;; esac)}",
            "  : ${x:-$(case q in $(case r in ($(case r in (a) : ;; esac)) : ;; esac)) a=$(b) ;; esac)}",
            # ⛔ THE SHAPE THE COUNT COLLISION DID NOT CATCH (#15098 review round 12): it
            # resolved to **54 against bash's 72** before the explicit refusal, with the tail
            # left readable as code. `bash -n -c` rc 0, len 72.
            "  : ${x:-$(case q in $(case r in z) : ;; esac)) echo } ;; esac) ; fi ; }",
        ):
            _parse = subprocess.run(["bash", "-n", "-c", _line],
                                    capture_output=True, text=True)
            assert _parse.returncode == 0, (
                "this row's premise is that bash ACCEPTS the line — a shape bash rejects "
                f"demonstrates no hazard: {_line!r} {_parse.stderr.strip()}")
            assert _parameter_expansion_end(_line, 4) is None, (
                "this shape is DECLARED UNMODELLED: the walk must REFUSE it (fail-closed), "
                "not certify an extent it cannot compute. If per-level case depth was just "
                "modelled, replace this assertion with the extent assertion "
                f"(`== len(line)`); do not delete the row: {_line!r}")
            assert _bash_code_text(_line) is None, (
                f"a refused extent must leave the line unreadable, never half-blanked: {_line!r}")

    def test_esac_as_the_case_head_never_closes_the_case(self):
        r"""⛔ `esac` IS ALSO A LEGAL `case` HEAD, AND POPPING THERE LEFT THE TAIL AS CODE
        (#15098 review round 6, P1 — MEASURED, and it shipped ungraded).

        The closer branch ran whenever the walk was not accumulating a pattern list —
        `_cases[-1] != "pattern" or _first` — which `await_in` SATISFIES. So in

            : ${x:-$(case esac in x|esac) echo BODY } ;; esac)}

        the word `esac` right after `case` popped the frame before `in` was ever read, so the
        pattern list started with `_first = False`, the literal alternative `esac` could not
        close anything either, and the pattern's own `)` was taken as the SUBSTITUTION's:
        extent **43 against bash's 53**, leaving `;; esac)}` READABLE AS CODE. That is the
        fail-OPEN direction — a synthesised closer the guard does not have.

        ⛔ THE TRIGGER IS THE WORD ALONE: the same line with `zz` as the case head measured
        51 == len, which is why the shape looked correct. ⛔ WHAT GRADES THIS IS THE `_cmd`
        HALF, NOT THE `await_in` EXCLUSION (#15098 review round 9, P2 — MEASURED): admitting
        `await_in` while keeping `_cmd` (`(_cases[-1] in ("body", "await_in") and _cmd)`)
        leaves the suite GREEN, so this row does not falsify the phase exclusion on its own —
        the `_cmd` gate is what stops the shape. The `await_in` exclusion is kept as the
        explicit statement of the phase rule (bash has no `esac` closer before `in`), and is
        DECLARED ungraded-independently here rather than credited with a grading it does not
        have. Reverting the WHOLE condition to `_cases[-1] != "pattern" or _first` reds THREE
        rows (#15098 review round 10, P2 — MEASURED: `3 failed, 182 passed`): this row,
        `test_esac_as_an_argument_never_closes_the_case`, and
        `test_an_arithmetic_pattern_inside_a_case_keeps_the_extent` (which reds on the
        `case esac in $((case))|y` shape, `43 == 53`). An earlier form of this sentence said
        TWO, which was true before that shape existed.

        A body may also be terminated by `esac` (or `;`) with NO `;;`, and both are
        `bash -n` rc 0 — measured — so the branch keeps `body`, and keeps a pattern list at
        its FIRST alternative; only the `await_in` phase is dropped.
        """
        for _line in (
            "  : ${x:-$(case esac in x|esac) echo BODY } ;; esac)}",
            "  : ${x:-$(case esac in (esac) echo BODY } ;; esac)}",
            "  : ${x:-$(case q in a) : ; esac) echo BODY }",
            "  : ${x:-$(case q in a) : ;; esac) echo BODY }",
        ):
            _parse = subprocess.run(["bash", "-n", "-c", _line],
                                    capture_output=True, text=True)
            assert _parse.returncode == 0, (
                "this row's premise is that bash ACCEPTS the line — a shape bash rejects "
                f"demonstrates no hazard: {_line!r} {_parse.stderr.strip()}")
            assert _parameter_expansion_end(_line, 4) == len(_line), (
                "`esac` used as the case HEAD (or as a body's terminator) closed the "
                "`case` frame at the wrong phase, so the pattern list's `)` was read as the "
                "substitution's closer and the extent was cut short, leaving the tail "
                f"readable as code: {_line!r}")
            assert _bash_code_text(_line) is not None, (
                f"a `bash -n`-clean line must be READABLE, not refused: {_line!r}")

    def test_esac_as_an_argument_never_closes_the_case(self):
        r"""⛔ AN `esac` ARGUMENT IS NOT A CLOSER, AND GETTING IT WRONG SYNTHESISES A `fi`
        (#15098 review round 7, P2 — MEASURED; the false-GREEN direction, #2140).

        bash terminates a case from a body only where `esac` starts a COMMAND — the same
        rule this file states for `fi`. A `body` arm that pops on the WORD alone therefore
        closes a frame on `echo esac`, and on

            : ${x:-$(case x in a) echo esac ;; b) echo y } ;; esac) ; fi ; }

        (`bash -n -c` rc 0) that measured extent **48 against len 66**: the tail
        ` ;; esac) ; fi ; }` stayed READABLE AS CODE and `_arm_line_tokens` minted a
        `close` at **60** — a `fi` CLOSER bash does not have, so a downstream guard reads a
        closing arm that was never opened. That is a false GREEN, the worst direction this
        module can fail in.

        Gating the arm on `_cmd` fixes both halves: the extent is `len`, and no closer is
        minted. This row is what grades the gate — dropping the `_cmd` half reds it.
        """
        _line = "  : ${x:-$(case x in a) echo esac ;; b) echo y } ;; esac) ; fi ; }"
        _parse = subprocess.run(["bash", "-n", "-c", _line],
                                capture_output=True, text=True)
        assert _parse.returncode == 0, (
            "this row's premise is that bash ACCEPTS the line: "
            f"{_line!r} {_parse.stderr.strip()}")
        _extent = _parameter_expansion_end(_line, 4)
        assert _extent == len(_line), (
            "an `esac` used as an ARGUMENT closed the `case` frame, so the extent was cut "
            f"at {_extent} of len {len(_line)} and the tail was left readable as code")
        _code = _bash_code_text(_line)
        assert _code is not None, (
            f"a `bash -n`-clean line must be READABLE, not refused: {_line!r}")
        assert [t for t in _arm_line_tokens(_code) if t[1] == "close"] == [], (
            "the blanked tail still carries a `fi` CLOSER bash does not have, so a "
            f"guard would read a closed arm that was never opened: {_arm_line_tokens(_code)!r}")

    def test_a_separator_still_puts_the_next_word_in_command_position(self):
        r"""⛔ A BARE `;` IS AN ORDINARY SEPARATOR, AND SAYING SO IS LOAD-BEARING AND WAS
        UNGRADED (#15098 review round 6, P2 — MEASURED).

        After a `;;`/`;&` that closes a body the next token is a PATTERN, but after any other
        separator (`;`, `&`) it is a COMMAND — so a `case` there opens a case. The line
        `_cmd = True  # an ordinary separator` carries that, and flipping it to `False` left
        the WHOLE SUITE GREEN (`181 passed`), i.e. the answer was unobservable.

        The shape that distinguishes it:

            : ${x:-$(: ; case q in x) echo } ;; esac)}

        `case` after the `;` opens a case, its pattern's `)` closes the pattern list, and the
        substitution runs to the final `}` — bash measures 44 == len. With `_cmd = False` the
        `case` opened nothing, `x)` was taken as the substitution's closer, and the extent
        came back **34**, leaving ` echo } ;; esac)}` readable as CODE — the fail-OPEN
        direction. `bash -n -c` accepts the line (rc 0), so the premise is the vendor's.
        """
        _line = "  : ${x:-$(: ; case q in x) echo } ;; esac)}"
        _parse = subprocess.run(["bash", "-n", "-c", _line],
                                capture_output=True, text=True)
        assert _parse.returncode == 0, (
            "this row's premise is that bash ACCEPTS the line: "
            f"{_line!r} {_parse.stderr.strip()}")
        _extent = _parameter_expansion_end(_line, 4)
        assert _extent == len(_line), (
            "a `case` opened after a bare `;` was read as an argument, so its pattern's "
            "`)` closed the substitution early and the tail was left readable as code: "
            f"extent {_extent} against len {len(_line)}")
        assert _bash_code_text(_line) is not None, (
            f"a `bash -n`-clean line must be READABLE, not refused: {_line!r}")

    def test_a_parameter_expansion_pattern_is_not_a_keyword(self):
        r"""⛔ `${…}` IS A NAME AND A PATTERN, NOT CODE, AND BASH TOKENIZES NEITHER `if` NOR
        `fi` THERE (#15067 review round 37, P1/A — MEASURED, end-to-end).

        `_bash_code_text` blanked `#` comments and quoted spans only, so
        `${drift_title%;if }` and `${drift_title%;fi;}` were read as an OPENER and a CLOSER.
        Two lines were enough, `bash -n` rc 0:

            arm:  if true; then :; fi; : ${drift_title%;if }     -> scan +1, bash 0
            RED:  bash … resolve --title t --why w
            RED:  : ${drift_title%;fi;}                          -> scan -1, bash 0

        Measured: derived end (48, 204) against a real 202, `outside == []` (GREEN), the
        RC=1 run's stub receiving `resolve --title t --why w`, and the whole suite
        `163 passed`. The inflation half needs no heredoc and no `case`, so #15070's declared
        fix would not have closed it.

        ⛔ "UNDER-counts, so it can only truncate — never widen" WAS MEASURED FALSE (#15067
        review round 39, P2/B): over-blanking an expansion can swallow the guard's `else`,
        which makes EVERY arm line read INSIDE — a widening, and a measured false PASS (the
        bare-`(` P0/A of the same round). The honest statement is the narrower one: the
        content of a `${…}` is not code, so blanking it cannot invent an `if`/`fi`; the
        EXTENT is where the risk lives, and the extent is bash's for the shapes
        `_parameter_expansion_end` models. A shape it does not model is the #15070 class.
        """
        script = _script()
        lines = script.splitlines()
        _start, _end = _green_arm_line_span(lines)
        mutant = list(lines)
        mutant[_start + 2] = "  if true; then :; fi; : ${drift_title%;if }"
        mutant.insert(
            _end + 1,
            "  bash .github/scripts/auto-file-issue.sh resolve --title t --why w")
        mutant.insert(_end + 2, "  : ${drift_title%;fi;}")
        _s2, _e2 = _green_arm_line_span(mutant)
        assert _e2 == _end, (
            "a `${…}` PATTERN was counted as an `if`/`fi` reserved word: the arm's end is "
            f"{_e2}, the guard's real `fi` is {_end} — bash tokenizes neither there")
        _, outside = _ledger_resolve_scan("\n".join(mutant))
        assert outside, (
            "a red-arm substrate resolve read INSIDE because `${…}` pattern text was "
            f"counted as keywords: {outside!r}")

    def test_the_bare_word_eli_is_not_a_branch(self):
        """⛔ `e(?:lse|li(?:f)?)` SPELLED `elif` AS `e`+`lif`, SO `li` ALONE MATCHED (#15023
        review, P3 — MEASURED): `for eli in a; do :; done` was read as a branch line and red
        the pin on a correct artifact. The alternation is spelled out; this row reds on the
        revert.
        """
        # ⛔ INSERT IT BEFORE THE ARM's OWN RESOLVES, not after them (#15023 review —
        # MEASURED). Placed at the arm's `fi` it moves nothing, so the row passed even with
        # the over-matching alternation restored — it graded an empty set. At `_start + 1`
        # a false branch start swallows the three legitimate resolves and the row reds.
        lines = _script().splitlines()
        _start, _end = _green_arm_line_span(lines)
        mutated = "\n".join([*lines[:_start + 1], "  for eli in a; do :; done",
                             *lines[_start + 1:]]) + "\n"
        _, outside = _ledger_resolve_scan(mutated)
        assert outside == [], (
            "the bare word `eli` in a `for` loop was read as the guard's `else`/`elif` "
            f"branch — a false BLOCK: {outside!r}")

    def test_a_balanced_one_liner_in_the_arm_does_not_hide_the_guards_branch(
            self, tmp_path, monkeypatch):
        """⛔ THE WEAK-LEXER TOLERANCE WAS THE LAST UNGRADED RULE OF `_guard_else_start`
        (#15023 review cycle 9, P2/A — MEASURED, and the finding is about the GRADE, not
        the rule).

        Every OTHER rule in that block reds on its own revert. This one — count `if`/`fi`
        PER LINE with `_bash_code_text` + `_IF_OPENER_RE`/`_FI_CLOSER_TAIL_RE`, so an
        ordinary balanced one-liner is NEUTRAL — had nothing that could fail: restoring the
        pre-fix column-0 reading (`_code = lines[_i].strip()`, `re.match(r"^if\b")`) left
        the whole suite green.

        That revert is not cosmetic. bash runs `if true; then :; fi` as a no-op and keeps
        going, but the column-0 reader bumps the depth on the `if` and never decrements it
        (the `fi` is not at column 0), so the GUARD's own `else` is read at depth 2,
        `_else_start` comes back None, and the guard's NEGATIVE branch — where a resolve
        runs on a RED reading — is classified INSIDE again. The pin then certifies GREEN on
        the #2140 hazard it exists to refuse:

            if true; then :; fi                      (inside the green arm)
            …
            else resolve_ledger "$drift_title" …     (the guard's branch)
            fi

        MEASURED both directions: shipped → the pin raises "RED reading"; column-0 revert →
        `_ledger_resolve_scan` returns `outside == []` and the pin PASSES.

        The one-liner is inserted at `_start + 1` (INSIDE the arm) and the branch before the
        arm's closing `fi`, both located by the span — an insertion at the END of the step
        lands outside the arm and grades nothing, which is why the earlier attempt at this
        row was withdrawn rather than shipped.
        """
        body = WORKFLOW.read_text(encoding="utf-8")
        lines = body.splitlines(keepends=True)
        _start, _end = _green_arm_line_span(lines)
        _ind = lines[_end][: len(lines[_end]) - len(lines[_end].lstrip())]
        lines[_start + 1:_start + 1] = [f"{_ind}  if true; then :; fi\n"]
        _end += 1                       # the arm's closing `fi` moved down with the insert
        lines[_end:_end] = [
            f"{_ind}else\n",
            f'{_ind}  bash .github/scripts/auto-file-issue.sh resolve --title t || true\n',
        ]
        mutated = tmp_path / "consent-key-drift.yml"
        mutated.write_text("".join(lines), encoding="utf-8")
        monkeypatch.setitem(globals(), "WORKFLOW", mutated)
        # NON-VACUITY, by POSITION rather than by presence (a bare `assert _s < _e` is a
        # tautology — see the guard's-OWN-`else` row). Both inserts must sit INSIDE the
        # arm's `if … fi` span, or this row grades a resolve that is merely outside the block.
        _lines = mutated.read_text(encoding="utf-8").splitlines()
        _s, _e = _green_arm_line_span(_lines)
        _oneline_at = next(
            _i for _i in range(_s, _e + 1) if _lines[_i].strip() == "if true; then :; fi")
        _else_at = next(
            _i for _i in range(_s, _e + 1) if _lines[_i].strip() == "else")
        assert _s < _oneline_at < _else_at < _e, (
            "the crafted balanced one-liner and guard `else` are not both INSIDE the green "
            f"arm's span, so this row is grading something else: span=({_s}, {_e}), "
            f"one-liner at {_oneline_at}, else at {_else_at}")
        with pytest.raises(AssertionError, match="RED reading"):
            TestARedReadingStillFailsLoudly().test_no_ledger_resolve_is_reachable_from_a_red_reading()

    def test_an_arm_line_ending_in_the_word_fi_does_not_hide_the_guards_branch(
            self, tmp_path, monkeypatch):
        r"""⛔ THE TWO READERS MUST USE ONE GRAMMAR, AND NOTHING GRADED THAT THEY DID.
        (#15023 review round 23, P1/A — MEASURED, and the shape is an INERT ENFORCER.)

        `_guard_else_start`'s comment claimed "THE SAME GRAMMAR `_green_arm_line_span` READS,
        NOT A SECOND ONE" — while its END-OF-LINE accounting applied `opens - closers` to
        EVERY line. `_green_arm_line_span` attributes a line's `fi` only when the line STARTS
        with `if` or IS a bare `fi` line, so a stray `fi` WORD on an ordinary line closes
        nothing there. One innocent arm line was therefore enough to drive the else walk's
        depth to 0, return `None` SILENTLY, and leave the guard's NEGATIVE branch classified
        INSIDE — the exact #2140 hazard the rule exists to refuse, switched off by an edit
        that changes no argv. Measured triggers, each with the suite fully green:

            echo fi   ·   x=fi   ·   printf '%s\n' fi   ·   echo done fi

        MEASURED both directions at the shipped head: with the shared grammar the scan names
        the guard's branch for all four; with the per-line revert the scan returns
        `outside == []` and the pin PASSES while bash closes the ledger (`ARG1=[resolve]`,
        rc=0).

        The probe line is inserted at `_start + 1` (INSIDE the arm) and the branch before the
        arm's closing `fi`, both located by the span — an insert at the END of the step lands
        outside the arm and grades nothing.
        """
        body = WORKFLOW.read_text(encoding="utf-8")
        lines = body.splitlines(keepends=True)
        _start, _end = _green_arm_line_span(lines)
        _ind = lines[_end][: len(lines[_end]) - len(lines[_end].lstrip())]
        lines[_start + 1:_start + 1] = [f"{_ind}  echo fi\n"]
        _end += 1                       # the arm's closing `fi` moved down with the insert
        lines[_end:_end] = [
            f"{_ind}else\n",
            f"{_ind}  bash .github/scripts/auto-file-issue.sh resolve --title t || true\n",
        ]
        mutated = tmp_path / "consent-key-drift.yml"
        mutated.write_text("".join(lines), encoding="utf-8")
        monkeypatch.setitem(globals(), "WORKFLOW", mutated)
        # NON-VACUITY BY POSITION, not by presence: both inserts must sit INSIDE the arm's
        # `if … fi` span, or this row grades a resolve that is merely outside the block.
        _lines = mutated.read_text(encoding="utf-8").splitlines()
        _s, _e = _green_arm_line_span(_lines)
        _fiword_at = next(_i for _i in range(_s, _e + 1)
                          if _lines[_i].strip() == "echo fi")
        _else_at = next(_i for _i in range(_s, _e + 1) if _lines[_i].strip() == "else")
        assert _s < _fiword_at < _else_at < _e, (
            "the crafted `echo fi` arm line and the guard `else` are not both INSIDE the "
            f"green arm's span, so this row grades something else: span=({_s}, {_e}), "
            f"`echo fi` at {_fiword_at}, else at {_else_at}")
        # …and the two readers must AGREE on this artifact, which is the property the revert
        # broke: the else walk finding the branch is exactly the span reader's `fi`.
        with pytest.raises(AssertionError, match="RED reading"):
            TestARedReadingStillFailsLoudly().test_no_ledger_resolve_is_reachable_from_a_red_reading()

    def test_a_mid_line_fi_in_the_arm_does_not_hide_the_guards_branch(
            self, tmp_path, monkeypatch):
        r"""⛔ THE ELSE WALK WAS LEFT ON THE PRE-ROUND-31 CLOSER GRAMMAR, SO THE TWO READERS
        DISAGREED SILENTLY (#15067 review finding 1, P2 — MEASURED).

        Round 31 taught `_green_arm_line_span` to count a readable `fi` WHEREVER it stands on
        a line (`echo x; fi` closes what `if true; then :` opened). `_guard_else_start` kept
        the old rule — a line's delta applied only when the line STARTS with `if` or IS a bare
        `fi` — so its depth became an INFLATION of the span reader's, the guard's own `else`
        was read at depth 2 instead of 1, `_else_start` came back `None`, and the guard's
        NEGATIVE branch was classified INSIDE. That is the #2140 hazard this file exists to
        refuse, and it is a strict loss of fail-closedness: pre-round-31 the same artifact
        RAISED ("has no closing fi THIS SCAN CAN READ") because a mid-line `fi` closed
        nothing in either reader.

        MEASURED at the review head (`9d593df7124`) on the checked-in step with this nested
        block inserted INSIDE the arm and a crafted `else` resolve: the scan returned
        `inside=[200, 201, 202, 205] outside=[]` — GREEN — and the pin PASSED. With both
        readers on the one shared walk: `outside` names the crafted resolve and the pin
        raises. `bash -n` rc 0 on the shape; `echo x; fi` is ordinary bash.
        """
        body = WORKFLOW.read_text(encoding="utf-8")
        lines = body.splitlines(keepends=True)
        _start, _end = _green_arm_line_span(lines)
        _ind = lines[_end][: len(lines[_end]) - len(lines[_end].lstrip())]
        lines[_start + 1:_start + 1] = [
            f"{_ind}  if true; then :\n",
            f"{_ind}    echo x; fi\n",
        ]
        _end += 2                       # the arm's closing `fi` moved down with the insert
        lines[_end:_end] = [
            f"{_ind}else\n",
            f'{_ind}  bash .github/scripts/auto-file-issue.sh resolve --title t || true\n',
        ]
        mutated = tmp_path / "consent-key-drift.yml"
        mutated.write_text("".join(lines), encoding="utf-8")
        monkeypatch.setitem(globals(), "WORKFLOW", mutated)
        # NON-VACUITY BY POSITION, not by presence: the nested block AND the guard's `else`
        # must both sit INSIDE the arm's span, or this row grades a resolve that is merely
        # outside the block.
        _lines = mutated.read_text(encoding="utf-8").splitlines()
        _s, _e = _green_arm_line_span(_lines)
        _nested_at = next(_i for _i in range(_s, _e + 1)
                          if _lines[_i].strip() == "if true; then :")
        _closer_at = next(_i for _i in range(_s, _e + 1)
                          if _lines[_i].strip() == "echo x; fi")
        _else_at = next(_i for _i in range(_s, _e + 1) if _lines[_i].strip() == "else")
        assert _s < _nested_at < _closer_at < _else_at < _e, (
            "the crafted nested block, its mid-line `fi` and the guard `else` are not all "
            f"INSIDE the green arm's span, so this row grades something else: "
            f"span=({_s}, {_e}), nested at {_nested_at}, closer at {_closer_at}, "
            f"else at {_else_at}")
        with pytest.raises(AssertionError, match="RED reading"):
            TestARedReadingStillFailsLoudly().test_no_ledger_resolve_is_reachable_from_a_red_reading()

    def test_a_line_that_closes_the_guard_and_opens_a_block_ends_the_arm(self):
        r"""⛔ A NET DELTA CANNOT SEE ORDER, SO A LINE THAT CLOSES THE GUARD AND OPENS A BLOCK
        MOVED THE ARM ONE WHOLE BLOCK LATE (#15067 review finding 2, P2 — MEASURED).

        The removed round-30 rule was `elif re.fullmatch(r"fi\s*(?:;.*)?", stripped)`, which
        ended the arm at a line whose `fi` was the guard's own closer even when more code
        followed. Round 31 replaced it with a net `opens - closers`, so `fi; if [ -n "${V:-}" ];
        then` contributes `+1 -1 = 0` and the arm spans on to the NEXT readable `fi` — past the
        guard's real closer, over everything below it. That is exactly the widening this file
        names at "the derived end landed on the NEXT depth-0 `fi`, which can sit on the RED
        arm". The mid-line-opener refusal does not catch it either: its condition is
        `_opens > _closers`, i.e. `1 > 1` — false, so the line is COUNTED.

        MEASURED at the review head on the checked-in step, with that line replacing the arm's
        closing `fi` and a substrate `resolve` on the following line: the derived end moved
        from line 203 (the guard's real closer) to line 205, and the resolve sat INSIDE.
        Source order — the walk `_arm_line_tokens` + `_arm_depth_through` gives both readers —
        ends the arm at the closer, and the resolve is OUTSIDE (RED), which is what bash does:
        the second block is not the green arm and runs whatever `RC` is.
        """
        lines = _script().splitlines()
        _start, _end = _green_arm_line_span(lines)
        _ind = lines[_end][: len(lines[_end]) - len(lines[_end].lstrip())]
        mutated = [*lines[:_end],
                   f'{_ind}fi; if [ -n "${{V:-}}" ]; then',
                   f"{_ind}  bash .github/scripts/auto-file-issue.sh resolve --title t"
                   " || true",
                   *lines[_end:]]
        _s, _e = _green_arm_line_span(mutated)
        assert _e == _end, (
            "a line that CLOSES the guard and OPENS a block did not end the arm at its own "
            f"`fi`: derived end line {_e + 1}, the guard's real closer is line {_end + 1}. "
            "The arm now spans a block that runs whatever `RC` is, so a resolve there is "
            "classified INSIDE the green arm — the #2140 false PASS")
        _, outside = _ledger_resolve_scan("\n".join(mutated) + "\n")
        assert any("resolve --title t" in text for _, text in outside), (
            "the substrate `resolve` placed below the guard's real closer was classified "
            "INSIDE the green arm — it runs regardless of `RC`, so this is a false PASS on "
            f"the #2140 hazard: outside={outside!r}")

    def test_the_undecidable_reference_guard_keeps_the_two_emitter_over_blocks_red(self):
        r"""⛔ A GUARD THAT KEEPS TWO DECLARED OVER-BLOCKS RED, GRADED BY NOTHING.
        (#15023 review round 23, P3/B — MEASURED: removing `_decided_word`'s
        `return None if "$" in view` guard left the whole suite green.)

        The guard is not cosmetic. It is what makes the two declared emitter over-block
        channels RED: an UNRESOLVED reference in the `echo`/`printf` OPTION position and in
        the `printf` FORMAT position must stay undecidable, because treating it as the folded
        word DELETES the operand bash really passes. Without the guard both channels fold to
        `resolve` and go GREEN — two declared over-blocks deleted by a "simplification" with
        nothing to fail.

        MEASURED both directions: shipped → both spellings are entry points (RED, the declared
        over-block); guard removed → both read GREEN with the suite still passing.
        """
        script = _script()
        # `ambient_opt` / `ambient_fmt` are BOUND here so the row isolates the guard: with an
        # unbound name the `set -u` abort is what stops bash, not the guard.
        for spell in (
            'ambient_opt=-n\n'
            'bash .github/scripts/auto-file-issue.sh $(echo "$ambient_opt" resolve) --title x',
            'ambient_fmt=%s\n'
            'bash .github/scripts/auto-file-issue.sh $(printf "$ambient_fmt" resolve) --title x',
            # …and the UNBOUND spelling, which is the form the declared list names verbatim.
            'bash .github/scripts/auto-file-issue.sh $(echo "$ambient_opt_u" resolve) --title x',
            'bash .github/scripts/auto-file-issue.sh $(printf "$ambient_fmt_u" resolve) --title x',
        ):
            _, outside = _ledger_resolve_scan(script + "\n" + spell + "\n")
            assert outside, (
                "an unresolved reference in an emitter's OPTION/FORMAT position is now "
                "DECIDED — the undecidable-reference guard no longer holds, so a declared "
                f"over-block channel was deleted with nothing to fail: {spell!r}. "
                f"Got: {outside!r}")

    def test_every_legal_function_definition_spelling_is_read_the_same(self):
        r"""⛔ `_fn_opener`'s `(?:function\s+)?` ARM WAS UNGRADED (#15023 review round 23, P3/B
        — MEASURED: reverting it left the suite green).

        Bash accepts `name() {`, `name () {`, `name(){`, `function name {` and
        `function name() {`. `_bash_fn_char_span`/`_bash_fn_line_span` locate the step's
        helper through this one pattern, so a respelling the pattern refuses raises "the step
        defines no `resolve_ledger() {`" — a loud but measurably FALSE diagnosis, and a false
        BLOCK on a semantics-free edit. Graded here so the tolerance cannot regress silently.
        """
        for opener in ("resolve_ledger() {", "resolve_ledger () {", "resolve_ledger(){",
                       "function resolve_ledger {", "function resolve_ledger() {"):
            text = f"{opener}\n  bash .github/scripts/auto-file-issue.sh resolve --title t\n}}\n"
            _s, _e = _bash_fn_char_span(text, "resolve_ledger")
            assert 0 <= _s < _e <= len(text), (
                f"a legal function-definition spelling was not located: {opener!r} -> "
                f"({_s}, {_e}) of {len(text)}")
            assert text[_s:_e].rstrip().endswith("}"), (
                f"the derived definition span does not reach the closing brace: {opener!r} "
                f"-> {text[_s:_e]!r}")
        # …the negative control: a bare mention that only LOOKS like a definition is not one.
        for bare in ("resolve_ledger value", "echo resolve_ledger()", "if resolve_ledger"):
            with pytest.raises((AssertionError, StopIteration, ValueError, KeyError)):
                _bash_fn_char_span(bare, "resolve_ledger")

    def test_a_nameref_is_dereferenced_not_bound_to_the_literal_target_name(self):
        r"""⛔ A NAMEREF BOUND TO THE WRONG VALUE IS WORSE THAN AN UNDECIDED ONE.
        (#15023 review round 23, P2/A — MEASURED.)

        `declare -n ref=v` fell through `_ASSIGNMENT_RE`'s PLAIN-assignment alternative,
        which bound `ref` to the literal text `v` — so `$ref` folded to `v` (not `resolve`)
        and the scan produced a CONFIDENT GREEN while bash dereferenced the nameref and
        handed the substrate `resolve`:

            v=resolve; declare -n ref=v
            bash .github/scripts/auto-file-issue.sh "$ref" --title t     -> GREEN / bash: resolve

        MEASURED both directions: name2/`value2` (the pre-fix arm) → `outside == []`; the
        nameref arm → the call is an entry point. The negative control below keeps the fix
        from manufacturing a false BLOCK: a nameref to a NON-resolve value must stay GREEN.

        ⛔ THIS ROW GRADES THE **TOP-LEVEL** SPELLINGS ONLY. The in-a-helper form
        (`book() {{ local -n r=v; … }}; v=resolve; book`) is STILL GREEN and is the declared
        "a helper that … reads a step-level binding" residual — an earlier cut of this
        docstring printed that shape as one of the two measurements this fix addresses, which
        asserted a closure the arm does not provide (#15023 review round 25, P1/A — MEASURED).
        """
        script = _script()
        for decl in ("declare -n ref_p=v", "local -n ref_p=v", "typeset -n ref_p=v"):
            mutant = (script + "\n" + "v=resolve; " + decl + "\n"
                      + 'bash .github/scripts/auto-file-issue.sh "$ref_p" --title t\n')
            _, outside = _ledger_resolve_scan(mutant)
            assert outside, (
                "a NAMEREF to a `resolve` value was read as the literal target NAME, so "
                "the scan produced a decided WRONG value and certified GREEN while bash "
                f"dereferenced it: {decl!r}. Got: {outside!r}")
        # ⛔ A NAMEREF DEREFERENCES AT **EXPANSION**, NOT AT DECLARATION (#15023 review round
        # 24, P2/A — MEASURED). Binding the target's value as it stood when the declaration
        # ran is the SAME decided-wrong-value class, moved one line down: a rebind after the
        # declaration is invisible to it and the pin certifies GREEN while bash hands the
        # substrate `resolve`:
        #
        #     v=file; declare -n ref_p=v; v=resolve
        #     bash …/auto-file-issue.sh "$ref_p" --title t   -> scan GREEN, bash ARG1=[resolve]
        #
        # Storing the UNRESOLVED reference `${target}` makes the fold dereference it against
        # the bindings that hold WHEN THE LINE RUNS. Both spellings are graded so a re-freeze
        # of the declaration-time value reds HERE.
        for decl in ("declare -n ref_p=v", "local -n ref_p=v"):
            mutant = (script + "\n" + "v=file; " + decl + "; v=resolve\n"
                      + 'bash .github/scripts/auto-file-issue.sh "$ref_p" --title t\n')
            _, outside = _ledger_resolve_scan(mutant)
            assert outside, (
                "a NAMEREF was dereferenced at DECLARATION instead of at EXPANSION, so a "
                "rebind of the target after the declaration was invisible and the scan "
                "certified GREEN while bash passed `resolve` — the same decided-wrong-value "
                f"class, one line down: {decl!r}. Got: {outside!r}")
        # …and the fix does not over-block: a nameref to a value that is NOT `resolve` is
        # still an ordinary `file` call, which is not a ledger resolve.
        for safe in ("file", "fileresolve"):
            mutant = (script + "\n" + f"w={safe}; declare -n ref_s=w\n"
                      + 'bash .github/scripts/auto-file-issue.sh "$ref_s" --title t\n')
            _, outside = _ledger_resolve_scan(mutant)
            assert outside == [], (
                "a nameref to a NON-resolve value was red — the nameref arm is "
                f"manufacturing a false BLOCK: {safe!r} -> {outside!r}")
        # ⛔ THE DECLARED HOLE, PINNED GREEN ON PURPOSE (#15023 review round 25, P1/A —
        # MEASURED). A helper whose `local -n` target is bound at the CALL SITE is the
        # already-declared "a helper that … reads a step-level binding" residual, because
        # `_any_ledger_resolve_in_order` builds a FRESH EMPTY env for a definition's body.
        # It is pinned GREEN so the declaration is honest in BOTH directions: if a later
        # round closes it, THIS row reds and the declaration moves with the code — which is
        # the only way a declared gap stops being a claim with nothing behind it.
        _helper_nameref = (
            'book() { local -n r=v; '
            'bash .github/scripts/auto-file-issue.sh "$r" --title t; }\n'
            'v=resolve; book')
        _, _hn_outside = _ledger_resolve_scan(script + "\n" + _helper_nameref + "\n")
        assert _hn_outside == [], (
            "the IN-A-HELPER nameref shape is declared OPEN (a helper reading a step-level "
            "binding) and was pinned GREEN — it is now caught, so DELETE that declaration "
            f"rather than leaving a gap the code no longer has: {_hn_outside!r}")
        # …and a nameref whose TARGET is unbound stays undecided (GREEN), not a wrong value:
        # bash aborts under the step's `set -u`, so there is nothing to red.
        mutant = (script + "\ndeclare -n ref_u=v_unset_xyz\n"
                  + 'bash .github/scripts/auto-file-issue.sh "$ref_u" --title t\n')
        _, outside = _ledger_resolve_scan(mutant)
        assert outside == [], (
            "a nameref to an UNBOUND target was red — bash never reaches the call under "
            f"`set -u`, so this is a false BLOCK: {outside!r}")

    def test_a_hoisted_helper_that_resolves_THROUGH_A_BINDING_is_refused(self):
        """⛔ `_any_ledger_resolve_in_order` IS THE ONE DECIDER WHOSE OWN BODY WAS UNGRADED
        (#15023 review cycle 9, P2/A — MEASURED).

        Its docstring states that judging each line of a definition body against an EMPTY
        environment *"read it GREEN — the same fail-open class the main scan closes"*. The
        CALLED-helper row (o) above grades the other half of that rule, but ITS helper
        resolves the ledger LITERALLY (`bash …/auto-file-issue.sh resolve`), so
        `_is_ledger_resolve` finds it with an empty environment and the in-order threading is
        never exercised: reverting this function to
        `any(_is_ledger_resolve(t) for _i, t in pairs)` left the whole suite green.

        The shape that separates them binds the verb first and passes the REFERENCE, which is
        ordinary bash — a wrapper that hoists its own `local`:

            hoist_probe() { local v=resolve; bash …/auto-file-issue.sh "$v" --title t; }
            …
            hoist_probe "$drift_title" "RED-ARM"        (on the RED arm)

        With the bindings threaded IN ORDER the body is a resolver, the helper is tracked,
        and the CALL outside the green arm is an entry point (RED). With the empty-env
        reading the body matches nothing, the helper is dropped, and the pin certifies GREEN
        while bash hands the substrate `resolve` — the #2140 hazard.

        MEASURED both directions: shipped → `outside` names the call; in-order revert →
        `outside == []`.
        """
        lines = _script().splitlines()
        # ⛔ A NAME THE ARTIFACT DOES NOT ALREADY CONTAIN — the `bookkeep` collision row (o)
        # records why a fixed name reds a valid artifact.
        helper_name = "hoist_probe"
        while re.search(rf"\b{helper_name}\b", "\n".join(lines)):
            helper_name += "_x"
        helper_def = (f"{helper_name}() {{ local v=resolve; "
                      "bash .github/scripts/auto-file-issue.sh \"$v\" --title t; }")
        # NON-VACUITY: the crafted body must NOT be a resolver to an EMPTY environment, or
        # this row grades the literal spelling the row (o) helper already covers.
        assert not _is_ledger_resolve(" ".join(helper_def.split())), (
            "the crafted helper resolves the ledger WITHOUT its binding, so this row does "
            "not exercise `_any_ledger_resolve_in_order` at all")
        hoist_helper = "\n".join([helper_def, *lines]) + "\n"
        _h_lines = hoist_helper.splitlines()
        _, _h_fi = _green_arm_line_span(_h_lines)
        called_helper = "\n".join(
            [*_h_lines[:_h_fi + 1],
             f'{helper_name} "$drift_title" "RED-ARM"',
             *_h_lines[_h_fi + 1:]]) + "\n"
        assert called_helper != hoist_helper, (
            "the crafted CALL did not land — this row grades nothing")
        _, outside = _ledger_resolve_scan(called_helper)
        assert any(helper_name in t for _, t in outside), (
            "a hoisted helper whose BODY resolves the ledger through a BINDING was dropped "
            "along with its CALL: the body was judged against an empty environment, so `$v` "
            "matched nothing and the pin certified GREEN on a resolve bash really runs on "
            f"the RED arm — a false PASS. Got: {outside!r}")
