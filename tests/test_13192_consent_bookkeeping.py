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


#: A bash function DEFINITION header carrying its own `{`, in the spellings bash accepts:
#: `name() {`, `function name {`, `function name() {`. ONE authority decides what a
#: definition is — the span helper, the red-arm pin's def-span collection and the
#: brace-depth extractor all read these, so a new spelling is added in exactly one place.
#:
#: ⛔ ONE OF THE TWO MARKERS IS REQUIRED — `function NAME` or `NAME()`. Making BOTH
#: optional (an earlier cut of this constant) let a bare `WORD {` match, and that is NOT a
#: definition: bash reads `coproc { … }`, `time { … }`, `then { … }` as a real brace GROUP
#: that EXECUTES. The pin then exempted the whole group as a "definition body", so
#: `coproc {` ⏎ `resolve_ledger …` ⏎ `}` on the RED arm certified GREEN while the step
#: really resolved the ledger — a FALSE PASS, the one class that must never ship
#: (MEASURED: that mutant passed here and FAILED on the previous cut of this file).
_BASH_FN_DEF_RE = re.compile(
    r"^(?:function\s+([A-Za-z_]\w*)\s*(?:\(\s*\))?|([A-Za-z_]\w*)\s*\(\s*\))\s*\{")

#: The same header with the `{` on the FOLLOWING line — legal and common (`name()` ⏎ `{`).
#: ⛔ Without this the respell raised a bare `StopIteration` from the span helper: four
#: pins failed on a cosmetics-only edit, the exact "traceback blames the test rather than
#: the cosmetic edit" shape `_bash_fn_line_span` exists to remove.
#:
#: ⛔ `function NAME()` IS A SPELLING TOO, AND A HEADER MAY CARRY A TRAILING COMMENT
#: (#15023 review, P2 — MEASURED). Requiring `\s*$` missed both `function f()` ⏎ `{` and
#: `f()  # <args>` ⏎ `{`, which are ordinary bash, so either respell of the SHIPPED
#: `resolve_ledger` failed four pins with "the step defines no `resolve_ledger` shell
#: function in any spelling bash accepts" — a false block whose message claimed the
#: opposite of what the matcher did.
_BASH_FN_BRACE_NEXT_RE = re.compile(
    r"^(?:function\s+([A-Za-z_]\w*)\s*(?:\(\s*\))?|([A-Za-z_]\w*)\s*\(\s*\))"
    r"\s*(?:\\\s*)?(?:#.*)?$")


def _bash_fn_def_name(line: str) -> str | None:
    """The function NAME if `line` alone opens a bash function definition, else None."""
    m = _BASH_FN_DEF_RE.match(line.strip())
    return (m.group(1) or m.group(2)) if m else None


def _bash_fn_def_at(lines: list[str], i: int) -> tuple[str, int] | None:
    """`(name, index of the line carrying the opening '{')` if `lines[i]` opens one."""
    name = _bash_fn_def_name(lines[i])
    if name:
        return name, i
    m = _BASH_FN_BRACE_NEXT_RE.match(lines[i].strip())
    if not m:
        return None
    j = i + 1
    while j < len(lines) and not lines[j].strip():
        j += 1
    # ⛔ `startswith("{")`, not `== "{"`: `{ # <why>` is ordinary bash — the opening brace
    # opens a group and the rest of THAT line is a comment. Requiring the bare brace made a
    # semantics-free `resolve_ledger()` ⏎ `{ # c` respell unreadable, so the four extraction
    # arms failed on a cosmetic edit — the false-block shape this helper exists to remove.
    if j < len(lines) and lines[j].strip().startswith("{"):
        return (m.group(1) or m.group(2)), j
    return None


def _bash_fn_open_indent(lines: list[str], header: int, opened: int) -> int:
    """The indent of the line carrying the opening `{` — where the closing `}` must sit."""
    anchor = opened if lines[opened].lstrip().startswith("{") else header
    return len(lines[anchor]) - len(lines[anchor].lstrip())


def _bash_fn_closes_here(line: str) -> bool:
    """True when `line` is a closing `}` for a definition — alone, or with `;`/a comment.

    Bash attaches NO meaning to a brace's indentation and allows `};` and `} # why`, so
    the close is read from the TOKEN, not from an exact-column match.

    ⛔ `};` IS A CLOSE; `}; <COMMAND>` IS NOT (#15023 review, P1 — MEASURED). The first
    cut accepted any rest STARTING with `;`, so this line was read as a definition's close:

        }; close "$drift_title" "closing on a red reading"

    and because a def span INCLUDES its last line, the real ledger resolve after the `};`
    was exempted as "body" — the pin certified GREEN a red reading that closed the ledger
    (MEASURED: 59 passed). Bash runs the code after `};` (`bash -e -c 'f() { :; }; echo
    after'` → `after`), so only a BARE `;` (optionally followed by a comment) may follow
    the brace. Anything else is code and the line is graded, fail closed.
    """
    s = line.strip()
    if not s.startswith("}"):
        return False
    rest = s[1:].strip()
    if rest.startswith("#"):
        return True
    return rest.strip(";").strip() == "" or rest.strip(";").strip().startswith("#")


def _bash_fn_close_index(lines: list[str], opened: int, indent: int) -> int | None:
    """The LINE index of the `}` closing a definition opened at `lines[opened]`.

    ⛔ THE CLOSE IS FOUND BY BRACE DEPTH — `{` AND `}` MATCH, `}` ALONE DOES NOT (#15023
    review, P2 — MEASURED, and the premise two earlier cuts got wrong). "Bash closes the
    definition at the first `}` it meets" is FALSE for a group nested in the body
    (`bash -e -c 'f() {\n  {\n    echo inner\n  }\n  echo after\n}\nf'` prints BOTH lines),
    and "a `}` at the opening brace's indent" is false for ordinary bash, which attaches no
    meaning to indentation. Both cuts were right about the case in front of them and wrong
    about the rule; the rule is depth. The walk starts at the header's `{` and ends where
    depth returns to 0.

    ⛔ AND A CODE-CARRYING CLOSE IS UNREADABLE, NOT A REASON TO SEARCH ON (#15023 review,
    P1 — MEASURED). If the depth-0 `}` is followed by code (`}; bash …/auto-file-issue.sh
    resolve …`), the definition still ENDS there and the code still RUNS. Returning the
    line would free that code as "body" — the pin certified GREEN a red reading that closed
    the ledger — and searching PAST it reaches an unrelated `}` and frees the same line. So
    a code-carrying close returns `None`: the caller must treat it as a fail-closed
    no-exemption, exactly like an unclosed body.

    ⛔ DISCLOSED BOUNDARY, MEASURED AND NAMED RATHER THAN GLOSSED (#15023 review, P2 —
    MEASURED): heredocs are not modelled, and neither is `$'…'` — where `\'` is an ESCAPED
    quote, so this walk closes the string at the `\'` and (in the worst case) ends the span
    early or returns `None`. Both directions of that miss are fail-CLOSED for the
    exemption: an early close can only make a later `}` look like code (no span, the body
    graded), never free a line. Quotes and `#` notes ARE tracked, so a brace in text moves
    NO depth. Direction check, both ways: an unclosed quote or an unbalanced `{` leaves the
    walk unsettled, which returns `None` (no span, the body graded — a possible false
    block); a span can only be FREED by a walk that ends early, and every early end here
    returns `None` rather than a line. `{` was the inflating direction in the first cut —
    a brace in a string or a comment pushed the real close out of reach and freed the code
    AFTER the definition (MEASURED) — which is why the walk now uses the file's own quote
    and comment state machines instead of raw characters.

    ONE implementation for every caller — the span helpers and the red-arm pin's
    def-span collection — because two copies of this scan is how the `
  }`-vs-indent
    divergence arose in the first place.
    """
    del indent          # see the docstring: indentation carries no meaning in bash
    depth = 0
    quote: str | None = None
    escaped = False
    for j in range(opened, len(lines)):
        line = lines[j]
        prefix = ""
        k = 0
        while k < len(line):
            ch = line[k]
            if escaped:
                escaped = False
            elif quote is not None:
                # ⛔ A BRACE INSIDE A QUOTE IS TEXT, NOT A BRACE (#15023 review, P1 —
                # MEASURED). A RAW character walk counted a `{` inside `'a{'` or inside a
                # `# … {` note, so the depth never returned to 0 at the definition's real
                # close and the walk ran PAST it — the span then covered the code that
                # followed and `_in_a_def` exempted it: a top-level `resolve_ledger …`
                # read as "definition body" and the pin certified GREEN a red reading
                # bash really runs. (The mirror case, a stray `}`, is fail-closed; a `{`
                # is the INFLATING direction, which is why the first cut's "never frees a
                # line" claim was true of one brace and inverted for the other.)
                if quote == '"' and ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = None
            elif ch == "\\":
                escaped = True
            elif ch in "'\"":
                quote = ch
            elif ch == "#" and (not prefix.strip()
                                 or (prefix.endswith(_METACHAR_AFTER)
                                     and _final_char_is_unquoted(prefix))):
                # a `#` that BEGINS A WORD comments out the rest of THIS line, so a brace
                # after it is text. Same rule `_hash_begins_a_word` applies to a line.
                break
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    tail = line[k + 1:]
                    code = tail.split("#", 1)[0].strip().strip(";").strip()
                    return j if code == "" else None
                if depth < 0:
                    return None
            prefix += ch
            k += 1
        # ⛔ AN OPEN QUOTE AT END OF LINE KEEPS THE STRING OPEN — that is legal bash, and
        # the state is carried to the next line. If it never closes, the loop ends and
        # `None` is returned: unreadable -> no span -> fail closed.
    return None


def _bash_fn_header_tail(line: str) -> str | None:
    """The text AFTER the definition's matching `}` when it closes on THIS line.

    `None` means the definition does not close on this line (a multi-line body), which is
    a DIFFERENT answer from `""` (it closes, nothing follows). The caller needs both:
    `None` sends it to the closer search, `""` is a genuine one-line definition, and
    anything else is CODE that must be graded.

    ⛔ LEXICAL, LIKE EVERY OTHER READER HERE: quotes are not parsed, so a `}` inside a
    string literal closes the walk early. That is the disclosed boundary of this pin, not a
    new one — and the direction is fail CLOSED at the call sites that grade the line.
    """
    start = line.find("{")
    if start == -1:
        return None
    depth = 0
    for k in range(start, len(line)):
        ch = line[k]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return line[k + 1:]
    return None


def _bash_fn_closes_on_its_own_line(line: str) -> bool:
    """True when `line` opens AND closes a definition, with no CODE after the `}`.

    ⛔ THE EXEMPTION FOR A ONE-LINE DEFINITION RESTS ON THIS TEST, AND `"}" in line` WAS
    A FALSE PASS (#15023 review, P1 — MEASURED). Bash allows code after a definition on
    the same line, so this line on the RED arm really resolves the ledger:

        noop() { :; }; resolve_ledger "$drift_title" "closing on a red reading" || true

    A `}`-is-present test exempted the WHOLE line as a "definition body", so all 48 pins
    certified GREEN a red reading that closes the ledger — while `origin/main`'s own pin
    FAILED the same mutant (measured both ways). The exemption therefore requires the `}`
    to be the last significant token; a trailing `;` and a trailing comment are still the
    definition, and ANYTHING else is re-graded as code (fail closed).

    ⛔ THE TAIL COMES FROM THE MATCHING BRACE, NOT FROM `endswith("}")` (#15023 review,
    P1 — MEASURED). The string test was RIGHT and still useless: `resolve_\\`⏎`ledger` and a
    body containing a closing brace both fooled it, and it says nothing about WHERE the
    definition ended. `_bash_fn_header_tail` walks the depth from the opening `{`, so the
    tail is the text after the brace that actually closes THIS definition.
    """
    tail = _bash_fn_header_tail(line)
    if tail is None:
        return False
    return tail.split("#", 1)[0].strip().strip(";").strip() == ""


def _bash_fn_line_span(lines: list[str], name: str) -> tuple[int, int]:
    """The [first, last] LINE indices of a `name…` shell function in the step.

    ⛔ INDENTATION-DERIVED, LIKE THE ARM PINS (#14969 review, P2). Three arms that drive
    the EXTRACTED `resolve_ledger` located the end with a hard-coded
    `text.index("\\n  }\\n", start)`, which assumed the closing brace sits at exactly two
    spaces of the YAML-parsed script. A semantics-free re-indent of the green arm then
    raised `ValueError: substring not found` — a false BLOCK whose traceback blamed the
    test rather than the cosmetic edit. The closing brace is located by
    `_bash_fn_close_index` (strict indent first, then a tolerant arm), which survives any
    uniform re-indent AND the semantics-free `    }` / `} # end` spellings.

    ⛔ THE HEADER IS MATCHED IN EVERY SPELLING BASH ACCEPTS (`_BASH_FN_DEF_RE`, plus the
    `{`-on-the-next-line form), and an unreadable definition raises an ASSERTION naming
    what it looked for — never a bare `StopIteration`.
    """
    for i in range(len(lines)):
        hit = _bash_fn_def_at(lines, i)
        if hit is None or hit[0] != name:
            continue
        indent = _bash_fn_open_indent(lines, i, hit[1])
        end = _bash_fn_close_index(lines, hit[1], indent)
        assert end is not None, (
            f"the `{name}` definition at line {i + 1} has no closing `}}` at the indent of "
            f"its opening brace (line {hit[1] + 1}) — the span this helper derives is "
            "unreadable, so no verdict resting on it is evidence")
        return i, end
    raise AssertionError(
        f"the step defines no `{name}` shell function in any spelling bash accepts "
        f"(`{name}() {{`, `function {name} {{`, or `{name}()` with the `{{` on the next "
        "line) — the span this helper derives is unreadable, so no verdict resting on it "
        "is evidence")


def _bash_fn_script_span(text: str, name: str) -> tuple[int, int]:
    """The [start, end) CHARACTER span of a `name…` shell function in the step text."""
    lines = text.splitlines(keepends=True)
    first, last = _bash_fn_line_span(lines, name)
    return (sum(len(ln) for ln in lines[:first]),
            sum(len(ln) for ln in lines[:last + 1]))


def _bash_fn_char_start(text: str, name: str) -> int:
    """The CHARACTER offset of the `name` definition line in the step text.

    The brace-depth extractor starts from THIS rather than a literal
    `text.index(f"{name}() {{")`: a literal missed the `function name {` respell and
    raised a bare `ValueError` from `.index`, the same false-block class.
    """
    lines = text.splitlines(keepends=True)
    first, _last = _bash_fn_line_span(lines, name)
    return sum(len(ln) for ln in lines[:first])

#: The characters that END an unquoted word, so a `#` right after one BEGINS a comment.
#: GNU Bash Reference Manual §2, verbatim: "metacharacter: a character that, when unquoted,
#: separates words. A metacharacter is a space, tab, newline, or one of the following
#: characters: `|`, `&`, `;`, `(`, `)`, `<`, or `>`" — and §3.1.3, "a word begins at the
#: beginning of a line, after UNQUOTED whitespace, or after an operator".
#:
#: ⛔ THE SET IS THE SPEC'S, NOT AN APPROXIMATION (#15023 review, P1 and P2 — MEASURED).
#: An earlier cut carried `{`, which is NOT a metacharacter: `_t=1{` ⏎ `#; … resolve …`
#: glues to `_t=1{#; …` and bash RUNS the resolve (verified) while the pin called it a
#: comment and dropped it — a FALSE PASS. The same cut OMITTED `)`, `<` and `>`: a genuine
#: comment after a continued `)` was JOINED and red the pin — a false BLOCK (verified:
#: `(echo hi)` ⏎ `#; echo D` prints only `hi`, so `D` never runs).
_METACHAR_AFTER = (" ", "\t", "|", "&", ";", "(", ")", "<", ">")


def _quote_state_after(text: str, quote: str | None = None,
                       escaped: bool = False) -> tuple[str | None, bool]:
    r"""The `(open quote, live escape)` state after reading `text`, starting from `state`.

    ONE authority for the quote register (#15023 review, P1 — MEASURED). Bash's `#` rule and
    its word rules are decided by whether the character is INSIDE a quote — and a quote can
    be opened on one physical line and closed on another, so the register has to survive the
    line break, not just a `\` continuation:

        say="ledger state:
        # "; bash …/auto-file-issue.sh resolve …     # bash: `#` is inside the string, RUNS

    Lexical, like every other reader here: heredocs and `$'…'` are not modelled, and the
    direction of a miss is stated at each call site.
    """
    for ch in text:
        if escaped:
            escaped = False
            continue
        if quote == "'":
            if ch == "'":
                quote = None
            continue
        if quote == '"':
            if ch == "\\":
                escaped = True
            elif ch == '"':
                quote = None
            continue
        if ch == "\\":
            escaped = True
        elif ch in "'\"":
            quote = ch
    return quote, escaped


def _final_char_is_unquoted(pending: str) -> bool:
    r"""True when `pending`'s LAST character sits outside quotes and is not escaped.

    ⛔ "UNQUOTED" IS PART OF BASH'S RULE, AND A PLAIN `endswith` CANNOT SEE IT (#15023
    review, P1 — MEASURED). Two spellings where bash RUNS the red-arm resolve while a
    character-class test called it a comment (both verified in a real shell):

        echo "x \
        #"; bash …/auto-file-issue.sh resolve …   # ` ` is INSIDE an open dquote
        _t=1\ \
        #; bash …/auto-file-issue.sh resolve …     # ` ` is ESCAPED by the backslash

    Tracks the two states the rule needs — an open `'`/`"` and a live `\` escape — and
    answering "not unquoted" for anything it cannot settle keeps the decision on the
    JOIN side, which can only over-RED (category B) rather than hide a resolve (A).
    """
    quote: str | None = None
    escaped = False
    #: ⛔ A `)` THAT CLOSES A SUBSTITUTION DOES **NOT** END THE WORD (#15023 review, P1 —
    #: MEASURED). `_METACHAR_AFTER` carries `)` so that `(cmd)` + `#` reads as a comment,
    #: which is right for a bare subshell close — but the `)` of `$( )`, `$(( ))`, `<( )`
    #: and `>( )` continues the word, so bash GLUES the `#` and RUNS the rest:
    #:
    #:     bash -e -c 'echo $(date)\ \n#; printf RAN; echo'   ->  "…2026#" then "RAN"
    #:
    #: With no paren state the pin dropped the line and certified GREEN a red-arm resolve
    #: (MEASURED, with a recording `gh` stub showing the real search on the red arm). The
    #: stack records, per open paren, whether closing it continues the word; a `(` inside
    #: a substitution inherits that (so `$((1))` is word-continuing at BOTH closes).
    paren: list[bool] = []
    for idx, ch in enumerate(pending):
        final = idx == len(pending) - 1
        if escaped:
            escaped = False
            if final:
                final_unquoted = False      # the final char was escaped by `\`
            continue
        if quote == "'":
            if ch == "'":
                quote = None
            if final:
                final_unquoted = False      # inside, or closing, a single quote
            continue
        if quote == '"':
            if ch == "\\":
                escaped = True
                if final:
                    final_unquoted = False
                continue
            if ch == '"':
                quote = None
            if final:
                final_unquoted = False
            continue
        if ch == "\\":
            escaped = True
            if final:
                final_unquoted = False
            continue
        if ch in "'\"":
            quote = ch
            if final:
                final_unquoted = False
            continue
        if ch == "(":
            prev = pending[idx - 1] if idx else ""
            # ⛔ TUPLE MEMBERSHIP, NOT `in` ON A STRING: `"" in "$<>("` is TRUE, so a
            # `(` at index 0 would be misread as a substitution open and `(echo hi)` +
            # `#` would stop being a comment — a false RED on the case this table
            # already graded correctly (MEASURED: one existing case failed).
            paren.append(bool(paren and paren[-1]) or prev in ("$", "<", ">", "("))
            if final:
                final_unquoted = False
            continue
        if ch == ")":
            was_substitution = paren.pop() if paren else False
            if final:
                final_unquoted = not was_substitution
            continue
        if final:
            final_unquoted = True
    return final_unquoted


def _hash_begins_a_word(pending: str, line: str, in_quote: bool = False) -> bool:
    """True when `line`'s leading `#` starts a WORD — i.e. bash reads it as a comment.

    ⛔ BASH'S RULE IS PER-WORD, NOT PER-LINE (#15023 review, P1 — MEASURED, a FALSE
    PASS). `line.strip().startswith("#")` is the LINE rule, and it is wrong exactly where
    a DELETED backslash-newline glues the `#` onto the previous word: with the step
    written as

        _t=1\
        #; bash .github/scripts/auto-file-issue.sh resolve --title "$drift_title" --why x

    bash deletes the pair, reads `_t=1#; bash …` — the `#` begins NO comment, so the
    resolve RUNS (verified: the shell printed its own sentinel). A line rule discards the
    line, the pin reports GREEN, and `origin/main`'s own pin catches the same mutant — so
    it is a regression, not a residual. Ambiguity resolves to JOIN: over-joining can only
    over-RED (category B), while dropping a line hides a resolve (category A).
    """
    if not line.strip().startswith("#"):
        return False
    if in_quote:
        # ⛔ A `#` INSIDE A QUOTE OPENED ON AN EARLIER LINE IS NOT A COMMENT (#15023
        # review, P1 — MEASURED). `pending == ""` used to answer "the `#` opens its own
        # line" BEFORE the quote state was consulted, so an unterminated string carried
        # across a line break made the rest of that line disappear — and a resolve after
        # the closing quote really ran (bash: `echo "x` ⏎ `# "; echo RAN` → `x`, `# `,
        # `RAN`). The register is passed in from `_step_logical_lines`, which owns it.
        return False
    if pending == "":
        return True                          # the `#` opens its own line
    if not pending.endswith(_METACHAR_AFTER):
        return False                         # mid-word: no comment, the line is CODE
    return _final_char_is_unquoted(pending)   # "after UNQUOTED whitespace/or an operator"


def _step_logical_lines(lines: list[str]) -> list[tuple[int, str]]:
    """Join the step's `\\` continuations, keeping each logical line's FIRST index.

    ⛔ WHY THE JOIN IS NEEDED AT ALL (#14969 review, P3 — the evidence is a
    MEASUREMENT, not an example in this file): the step's substrate calls wrap
    their FLAGS onto a continuation (`:283` is `… auto-file-issue.sh resolve \\`
    with `--title/--why` below; `:478` is a single unwrapped line), so the verb is
    on the FIRST line at this head. A reviewer MEASURED that moving the verb onto
    the continuation — `bash …/auto-file-issue.sh \\` + `resolve …`, the shape a
    future edit takes when it wraps a longer call — left all 39 pins green before
    this join existed. The index kept is the PHYSICAL line the continuation STARTS
    on, so a failure message still names a real line.
    """
    out: list[tuple[int, str]] = []
    buf, start = "", None
    #: The quote register, carried across EVERY physical line — not only the `\`-continued
    #: ones (#15023 review, P1 — MEASURED). A string opened on line N and closed on line
    #: N+1 makes a `#` at the start of N+1 literal text, and bash runs whatever follows it.
    quote: str | None = None
    escaped = False
    for i, ln in enumerate(lines):
        if _hash_begins_a_word(buf, ln, in_quote=quote is not None):
            # ⛔ A BASH COMMENT ENDS AT ITS OWN LINE even with a trailing `\\`,
            # so it must not swallow the next physical line — that is the P2
            # false PASS this branch exists to close. Flush any pending join
            # first, then emit the comment as its own (skipped) line.
            if start is not None:
                out.append((start, buf))
                buf, start = "", None
            out.append((i, ln))
            continue
        if start is None:
            start = i
        # ⛔ BASH CONTINUES ONLY WHEN `\` IS THE LAST CHARACTER ON THE LINE. A `\`
        # followed by spaces does NOT continue (the backslash escapes the SPACE), so
        # `resolve\` + spaces ⏎ `… echo` stays two commands and must stay two lines
        # here too — `rstrip()` first would glue them and could hide or invent a
        # token. See the pair rule below for the continuation itself.
        if ln.endswith("\\"):
            # ⛔ BASH DELETES THE BACKSLASH-NEWLINE PAIR — IT DOES NOT REPLACE IT WITH A
            # SPACE (#15022-side review, P2 — MEASURED, a FALSE PASS). Concatenating a
            # space made `resolve_\` ⏎ `ledger "$t"` read as `resolve_ ledger`, so an
            # INTRA-TOKEN split of the verb was invisible while bash really ran it
            # (measured: sentinel printed and 2 `gh api search/issues` calls vs 1 in
            # the control, with the pin GREEN). Same for a split script path
            # (`auto-file-issue.\` ⏎ `sh resolve`). The harness's own wrapping keeps
            # its separating space because that space sits BEFORE the backslash, and
            # `" ".join(text.split())` normalises it; only the pair is dropped.
            buf += ln[:-1]
            quote, escaped = _quote_state_after(ln[:-1], quote, escaped)
            continue
        combined = buf + ln
        quote, escaped = _quote_state_after(ln, quote, escaped)
        if quote is not None:
            # ⛔ AN OPEN QUOTE CARRIES THE LINE BREAK (#15023 review, P1 — MEASURED). Inside
            # a string a newline is literal and the command CONTINUES, so flushing here
            # emitted the next physical line on its own — where a leading `#` was read as a
            # comment and the resolve after the closing quote silently ran:
            #     say="ledger state:
            #     # "; bash …/auto-file-issue.sh resolve …    (bash: `#` is string text)
            # Keeping the buffer open makes the two lines ONE logical line, which is what
            # bash reads. `start` stays on the line the logical line BEGAN, so a failure
            # still names it. An UNTERMINATED quote therefore swallows the rest of the
            # script into one line — over-RED (category B), never a hidden resolve (A).
            buf = combined
            continue
        out.append((start, combined))
        buf, start = "", None
    if start is not None:
        out.append((start, buf))
    return out

_GREEN_ARM_GUARD = 'if [ "${RC:-}" = "0" ]; then'

def _green_arm_line_span(lines: list[str]) -> tuple[int, int]:
    r"""The [guard, closing `fi`] LINE indices of the step's `RC == 0` green arm.

    ⛔ INDENTATION-DERIVED, NOT A CONSTANT (#14969 review cycle 2, P3). The closing `fi`
    is the first one at the GUARD's own indent, so the block survives the arm being
    re-indented as a whole.

    ⛔ A `fi` LINE ENDS THE GUARD EVEN WITH A TRAILING `;` OR COMMENT, AND THERE MUST BE
    EXACTLY ONE (#15022-side review, P1 — MEASURED, a FALSE PASS). Matching the text
    exactly skipped `fi # green arm`, and the search then latched onto the NEXT `fi` at
    the guard's indent — stretching the "green arm" over the RED arm, so a live ledger
    resolve there was certified as INSIDE the guard (measured: the red-arm pin GREEN and
    the whole file 48 passed, while a `gh` stub recorded 2 `search/issues` calls against 1
    in the control). A first-match search cannot tell the intended `fi` from a later one,
    so a SECOND candidate makes the block unreadable rather than a tie to break, and a
    line that starts with `fi` but does not parse is an assertion, not a skip.
    """
    starts = [i for i, ln in enumerate(lines) if ln.strip() == _GREEN_ARM_GUARD]
    assert len(starts) == 1, (
        f"expected exactly ONE `{_GREEN_ARM_GUARD}` guard in the step, found {len(starts)} at "
        f"{starts!r} — with the green arm's gate unrecognisable this pin cannot say "
        "what it protects")
    start = starts[0]
    indent = len(lines[start]) - len(lines[start].lstrip())
    fis: list[int] = []
    for j in range(start + 1, len(lines)):
        stripped = lines[j].strip()
        if not re.match(r"fi\b", stripped):
            continue
        if len(lines[j]) - len(lines[j].lstrip()) != indent:
            continue
        assert re.fullmatch(r"fi\s*;?\s*(?:#.*)?", stripped), (
            f"a `fi` at the green arm's indentation (line {j + 1}) does not parse as a "
            f"block terminator ({stripped!r}) — the block this pin measures is "
            "unreadable, so no verdict here is evidence")
        fis.append(j)
    assert len(fis) == 1, (
        f"expected exactly ONE `fi` closing the `{_GREEN_ARM_GUARD}` at line {start + 1}, found "
        f"{len(fis)} at {fis!r} — with more than one the green arm's extent is "
        "ambiguous, and a pin that guesses certifies a red-arm resolve as inside it")
    return start, fis[0]


def _bash_fn_def_spans(lines: list[str]) -> list[tuple[str, int, int]]:
    """Every `(name, first, last)` function-DEFINITION span in the step.

    ⛔ ONE AUTHORITY FOR "WHAT IS A DEFINITION AND WHERE DOES IT END" (#15023 review, P1
    — MEASURED). The red-arm pin carried its own copy of this scan, and the copy is where
    a FALSE PASS lived: the "does the definition END this line" test was consulted only
    when the closer search came back EMPTY — which it never does in a script this size,
    because `_bash_fn_close_index`'s tolerant arm accepts a `}`-only line at ANY indent. So
    an unmatched header swallowed the next 150 lines and exempted a real resolve sitting on
    its own line:

        noop() { :; }; resolve_ledger "$drift_title" "closing on a red reading" || true

    MEASURED at 6fa721c6 — the commit that claimed this class closed: that line on the RED
    arm left `test_no_ledger_resolve_is_reachable_from_a_red_reading` **GREEN**, and
    `_bash_fn_close_index` answered line 198 (`  }`) for a definition opened at line 48.
    The predicate was right (`_bash_fn_closes_on_its_own_line` returned False); it was
    unreachable. A unit pin on a predicate does not pin the exemption that consumes it.

    ⛔ THE HEADER DECIDES FIRST. If the definition's matching `}` is ON the header line, the
    definition ends THERE, and the header's tail decides whether the line is a definition
    (only `;`/a comment after the brace) or CODE (anything else — the line is graded, fail
    closed). Only a header whose braces do NOT close on that line consults the closer search,
    which is the arm the P2 false-block fix exists for (a `{` on the next line, or a `}`
    deeper-indented than the header).
    """
    spans: list[tuple[str, int, int]] = []
    i = 0
    while i < len(lines):
        hit = _bash_fn_def_at(lines, i)
        if hit is None:
            i += 1
            continue
        name, opened = hit
        if _bash_fn_header_tail(lines[opened]) is not None:
            if not _bash_fn_closes_on_its_own_line(lines[opened]):
                # ⛔ A DEFINITION **PLUS CODE** ON ONE LINE IS CODE: the exemption is
                # LINE-based, so freeing the line frees the code on it too.
                i += 1
                continue
            spans.append((name, i, opened))
            i = opened + 1
            continue
        # ⛔ A REJECTED CLOSE STOPS THE SCAN, AND THAT RULE LIVES IN `_bash_fn_close_index`
        # (#15023 review, P1 — MEASURED). `}; <command>` is not a close, and searching past
        # it reached an unrelated `}` several lines down, freeing the code on the true
        # close line:
        #     noop() {
        #       : ;
        #     }; bash .github/scripts/auto-file-issue.sh resolve …   ← really runs
        #     { echo "a group"
        #     }
        # This call site therefore does NOT re-check the first brace-starting line: the
        # search already returns None ("unreadable") instead of skipping ahead, and the
        # `end is None` arm below is the fail-closed no-exemption. A second copy of that
        # predicate here is how the two readers drifted apart the first time.
        end = _bash_fn_close_index(lines, opened,
                                   _bash_fn_open_indent(lines, i, opened))
        if end is None:
            # ⛔ AN UNCLOSED OR UNREADABLE DEFINITION IS NOT AN EXEMPTION — leave the line
            # graded (fail closed).
            i += 1
            continue
        spans.append((name, i, end))
        i = end + 1
    return spans


def _unquoted_mask(text: str) -> list[bool]:
    r"""Per-index: True when that character is CODE bash can run (lexical).

    ⛔ `$( … )` INSIDE DOUBLE QUOTES IS EXECUTED CODE, NOT PROSE (#15023 review, P1 —
    MEASURED, and a REGRESSION against the position rule this cut replaced). A FLAT quote
    register calls everything between the outer `"` prose — including a substitution bash
    runs. Verified in a real shell:

        bash -e -c 'af_resolve(){ echo "LEDGER-CALLED:$1"; }; echo "$(af_resolve d w)"'
        -> LEDGER-CALLED:d

    Four spellings of that shape were certified GREEN on the RED arm at the commit this
    fixes (`echo "$(af_resolve …)"`, `x="$(af_close_issue 5)"`,
    `echo "$(bash …/auto-file-issue.sh resolve …)"`), where the position rule it replaced
    had red them. A BACKTICK inside `"` executes the same way (`echo "`af_resolve …`"`),
    so it opens a body too.

    The register is therefore a STACK, not a single `quote` variable: a `$(`, a `$((`, or a
    backtick pushes a CODE body that is graded until its own close, and the enclosing quote
    resumes after it. `$'…'` (ANSI-C) is its own frame where `\` escapes — `$'a\'b'` does
    NOT close at the `\'` (the mirror of that desync is a false BLOCK, which is why the
    frame is modelled rather than left to the single-quote rule).

    DISCLOSED boundary, with its direction: a `case … in PATTERN)` inside `$( )` (a bare
    `)` that is not a paren close) and a heredoc body are not modelled. The stray `)`
    closes the body early, so the remainder of the outer string is read as PROSE until its
    closing quote — the fail-OPEN direction, and stated rather than left to be discovered.
    MEASURED as inert at this head rather than assumed so: the graded step's own
    substitutions are `"$(mktemp)"` (green and red arms alike), which contain no `case`
    pattern, and a `case` at TOP level is unaffected — its pattern `)` is not inside a
    substitution, so the body stack is never open when it is read.
    """
    mask: list[bool] = []
    #: One frame per open context, `[kind, paren_depth]` where `kind` is
    #: `code` (top level OR a substitution body — something bash RUNS), `backtick`
    #: (a backtick body — also code), `squote`, `ansic` ($'…') or `dquote`.
    stack: list[list] = [["code", 0]]
    escaped = False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        kind = stack[-1][0]
        mask.append(kind in ("code", "backtick") and not escaped)
        if escaped:
            escaped = False
            i += 1
            continue
        if kind == "squote":
            if ch == "'":
                stack.pop()
            i += 1
            continue
        if kind == "ansic":
            if ch == "\\":
                escaped = True      # `$'a\'b'` — bash does NOT close at the `\'`
            elif ch == "'":
                stack.pop()
            i += 1
            continue
        if kind == "dquote":
            if ch == "\\":
                escaped = True
            elif ch == '"':
                stack.pop()
            elif ch == "`":
                stack.append(["backtick", 0])       # `echo "`af_resolve …`"` RUNS
            elif ch == "$" and i + 1 < n and text[i + 1] == "(":
                mask.append(False)                  # the `(` itself is still quoted text
                stack.append(["code", 0])
                i += 2
                continue
            i += 1
            continue
        # kind is "code" or "backtick": an executable body.
        if ch == "\\":
            escaped = True
        elif ch == "'":
            stack.append(["squote", 0])
        elif ch == '"':
            stack.append(["dquote", 0])
        elif ch == "$" and i + 1 < n and text[i + 1] in "'\"":
            mask.append(False)                      # the quote character itself
            stack.append(["ansic" if text[i + 1] == "'" else "dquote", 0])
            i += 2
            continue
        elif ch == "`":
            if kind == "backtick":
                stack.pop()                         # this backtick CLOSES the body
            else:
                stack.append(["backtick", 0])
        elif ch == "(":
            stack[-1][1] += 1                       # a nested paren inside the body
        elif ch == ")" and kind == "code":
            if stack[-1][1] > 0:
                stack[-1][1] -= 1
            elif len(stack) > 1:
                stack.pop()                         # the body closes; the quote resumes
        i += 1
    return mask


#: ⛔ A QUOTED STRING HANDED TO AN EXECUTOR IS CODE, NOT PROSE (#15023 review, P1 —
#: MEASURED). `eval 'af_resolve "$t" "$w"'` and `bash -c 'af_resolve …'` run the quoted
#: text, so a quote-only rule certified GREEN while the ledger was really closed. When one
#: of these constructs appears UNQUOTED on the line, the whole line is graded quote-blind.
#:
#: ⛔ AND THE EXECUTOR IS RECOGNISED BY ITS OWN SHAPE, NOT BY A COMMAND POSITION
#: (#15023 review, P1 — MEASURED at the head this fixes: SIX more spellings certified GREEN
#: while bash really ran the ledger close). Two needless restrictions made that gap:
#:   · `-c` had to come IMMEDIATELY after the shell word, so a BUNDLED flag cluster
#:     (`bash -ec '…'`) and any prefix word (`env bash -c '…'`, `X=1 bash -c '…'`) were
#:     invisible. The flag is matched as `-[A-Za-z]*c[A-Za-z]*`, which is bash's own
#:     bundling (`-ec`, `-lc`, `-xc` are all `-c` plus another single-letter flag).
#:   · the shell word had to sit at a CHARACTER command position (`^`, `;`, `&`, `|`, `(`,
#:     newline) — the same subset error that `then`/`do`/`!`/`env X=1` exploited one cut
#:     earlier. It is now matched ANYWHERE untquoted, and the PATH form (`/bin/bash`) is
#:     accepted, because `bash` is judged by what it IS, not by what precedes it.
_EXEC_STRING_RE = (
    r"(?<![\w./-])(?:eval\b"
    r"|(?:[\w./-]*/)?(?:ba|z|k|da)?sh\b[^;|&\n]*?\s+-[A-Za-z]*c[A-Za-z]*\b)")


def _code_mask(text: str) -> list[bool]:
    r"""Per-index: True when that character is CODE the step can execute.

    Outside a quote is the default answer — and it is the WRONG one for an executor, whose
    quoted argument bash runs. `eval 'af_resolve "$t" "$w"'` and
    `bash -c 'af_resolve "$1" "$2"' _ "$t" "$w"` were both MEASURED GREEN (the ledger
    really closed) under a quote-only rule, so a line carrying an unquoted executor is
    graded quote-blind.

    ⛔ THE EXECUTOR'S TEXT IS GRADED QUOTE-BLIND, WHICH IS WHY THE PATH-OR-VERB FIX IS
    SAFE (#15023 review, P1). The widening below is what makes
    `bash ".github/scripts/auto-file-issue.sh" resolve …` (the shellcheck/lint edit that
    quotes the path) reachable at all; the token rules that consume it live in
    `_mentions_a_ledger_resolve`, where the asymmetry is argued.

    DISCLOSED residual: a string executed some OTHER way (a here-doc into `bash`, `xargs`,
    `find -exec`, `at`) is still read as prose. Each needs the same deliberate
    construction rather than an accidental edit — the class this pin already lists.
    """
    mask = _unquoted_mask(text)
    for m in re.finditer(_EXEC_STRING_RE, text):
        if all(mask[k] for k in range(m.start(), m.end()) if not text[k].isspace()):
            return [True] * len(text)
    return mask


def _matches_unquoted(pattern: str, text: str) -> bool:
    r"""True when `pattern` matches at least once wholly OUTSIDE quotes.

    ⛔ POSITION IS NOT THE DISCRIMINATOR — QUOTING IS (#15023 review, P1 — MEASURED). The
    command-position class (`^`, `;`, `&`, `|`, `(`, newline, `{`) was a SUBSET of bash's
    command positions: `then`, `do`, `else`, `!`, `env X=1`, `exec`, `eval` and a backtick
    are all command positions the class cannot see. MEASURED functionally, with the real
    substrate and a recording `gh` stub, `if [ "${VERDICT:-}" = "MISMATCH" ]; then
    af_resolve …; fi` on the RED arm issued a real `PATCH … state=closed` while all 89
    pins passed — a close on the reading that says the drift is real, which is the exact
    behaviour this whole file forbids. The pre-fix substring form caught it.

    So the token is matched ANYWHERE, and the only thing that disqualifies it is being
    inside a quote — which is what makes `af_main file --title "resolve the drift …"` and
    `echo "… af_close_issue:331 …"` prose rather than calls.
    """
    mask = _code_mask(text)
    for m in re.finditer(pattern, text):
        if all(mask[k] for k in range(m.start(), m.end()) if not text[k].isspace()):
            return True
    return False


def _mentions_a_ledger_resolve(text: str) -> bool:
    """True when `text` carries an ENTRY POINT that resolves the consent ledger.

    ONE token set for BOTH readers — the red-arm pin's line scan and the taint scan that
    decides whether a helper's body reaches a resolve. Two copies of this predicate is how
    the `af_resolve` gap survived one round of review (#15023 review, P2).

    ⛔ `af_resolve` IS A THIRD TOKEN, NOT AN EXTRA (#15023 review, P2 — MEASURED). The
    substrate supports library-only sourcing (`if [ "${AUTO_FILE_LIB_ONLY:-0}" != "1" ]`
    at `.github/scripts/auto-file-issue.sh:452`), so this is a SUPPORTED route that needs
    no obfuscation:

        AUTO_FILE_LIB_ONLY=1 source .github/scripts/auto-file-issue.sh
        af_resolve "$drift_title" "closing on a red reading" || true

    Neither `resolve_ledger` nor `auto-file-issue.sh` + `resolve` appears, so the pin read
    it as nothing and certified GREEN (MEASURED: 48 passed on that exact RED-arm mutant).
    The step's own prose names `af_resolve` (:199, :201), so this is the spelling a future
    edit is most likely to reach for. Parameterised wrappers (`f "$@"` called with
    `resolve`) remain DISCLOSED residual — see the pin's docstring. So does an executor's
    script argument with BOTH the path and the verb in the SAME quote styles
    (`bash "…/auto-file-issue.sh" "resolve"`): bash runs it, but no lint/shellcheck edit
    produces it (the measured spelling — a quoted PATH, an unquoted verb — is covered
    below), so it belongs to the deliberate-obfuscation class the pin already lists rather
    than to this cut's scope.

    ⛔ AND THE SAME LIBRARY EXPOSES TWO MORE CLOSE ROUTES (#15023 review, P2 — MEASURED,
    both certified GREEN before these tokens existed):

        af_main resolve --title … --why …     ← the documented dispatch (`usage` at
                                               :408-426 lists `file|resolve`), which the
                                               substrate forwards INTO `af_resolve`
        af_open_issue …; af_close_issue …     ← `af_close_issue` IS the close (:323)

    Both reach through the same library-only sourcing as `af_resolve`, so neither needs
    the deliberate obfuscation the disclosed residuals do. `af_main` is qualified by
    `\bresolve\b` because the same dispatcher also runs `file`, which is the SAFE arm.

    ⛔ THE DISCRIMINATOR IS QUOTING, NOT POSITION (#15023 review, P1 and P3 — MEASURED).
    Two shapes on the RED arm — which is mostly `echo`s — are PROSE and must stay GREEN:

        af_main file --title "resolve the drift when it clears" --body-file /tmp/x
        echo "the PATCH is sent by af_close_issue:331, which discards the status" >&2

    An earlier cut made that true by requiring a COMMAND POSITION, and paid for it with a
    measured category-A false PASS: `then`, `do`, `!`, `env X=1`, `eval`, `exec` and a
    backtick are all command positions that a character class misses, so
    `if [ … ]; then af_resolve "$t" "$w"; fi` on the RED arm issued a real
    `PATCH … state=closed` while all 89 pins passed. A token is therefore matched at ANY
    position, and the ONLY thing that disqualifies it is sitting inside a quote — which is
    exactly what makes the two lines above prose. `af_main` still has to carry `resolve` as
    its own argument, so the SAFE `file` arm cannot be reddened by its own title text.
    """
    return bool(
        _matches_unquoted(r"\bresolve_ledger\b", text)
        or _matches_unquoted(r"\baf_resolve\b", text)
        or _matches_unquoted(r"\baf_close_issue\b", text)
        # `resolve` must be af_main's OWN argument, not merely somewhere on the line.
        or _matches_unquoted(r"af_main\s+resolve\b", text)
        # ⛔ EITHER HALF UNQUOTED IS A CALL, AND THE VERB MUST STILL BE THERE (#15023
        # review, P1 — MEASURED). The PATH must not be the only qualifier:
        # `bash ".github/scripts/auto-file-issue.sh" resolve …` (the shellcheck/lint edit
        # that quotes the path) certified GREEN while bash really resolved the ledger. Nor
        # may the VERB be required unquoted — `auto-file-issue.sh "resolve" …` is a
        # measured false PASS. So: the line must CARRY `resolve`, and PATH-or-VERB must be
        # unquoted. Keeping the token search as a PRECONDITION is load-bearing: without it
        # the substrate's SAFE arm (`bash …/auto-file-issue.sh file --title …`, line 299 of
        # the step) meets "path unquoted" and reds — a false block the reviewer's sketch
        # would have introduced.
        or ("auto-file-issue.sh" in text
            and re.search(r"\bresolve\b", text) is not None
            and (_matches_unquoted(r"auto-file-issue\.sh", text)
                 or _matches_unquoted(r"\bresolve\b", text)))
    )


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
        _cause_match = re.search(r"\bsearch (?:fault|error|failure)\b", text)
        _cause_at = _cause_match.start() if _cause_match else -1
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
        # `unnegated_state_terms`) carries eleven tokens, so `cannot`, `can't`, `nothing`,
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
        passthrough = [ln for ln in _streams(done).splitlines()
                       if "matched" in ln and "look-alike" in ln]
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
        start = _bash_fn_char_start(script, "resolve_ledger")
        depth, i = 0, script.index("{", start)
        while True:
            if script[i] == "{":
                depth += 1
            elif script[i] == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        fn = script[start:i + 1]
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
        start, end = _bash_fn_script_span(script, "resolve_ledger")
        fn = script[start:end]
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
        start, end = _bash_fn_script_span(script, "resolve_ledger")
        fn = script[start:end]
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
        start, end = _bash_fn_script_span(script, "resolve_ledger")
        fn = script[start:end]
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
        outside that guard reds here. The block's extent is read
        from the guard's own indentation, which is what makes this robust to the arm being
        re-indented as a whole. The helper's own DEFINITION is excluded from the count: a
        shell function resolves nothing until it is CALLED, so hoisting the inert
        `resolve_ledger() { … }` above the guard is behaviourally identical and stays green
        (#14969 review, P2 — an earlier cut counted the definition's body as an entry point
        and false-blocked that artifact).

        ⛔ THE MATCH IS ON THE LOGICAL LINE, NOT ON A LITERAL SUBSTRING (#14969 review,
        P3 — MEASURED). A literal `"auto-file-issue.sh resolve"` is defeated by one added
        quote or variable — `auto-file-issue.sh "resolve" …`, `v=resolve; bash … "$v" …`
        and `s=…auto-file-issue.sh; bash "$s" resolve …` each left this pin GREEN while a
        real resolve would run. So a logical line counts when it names
        `auto-file-issue.sh` AND carries `resolve` as its own word, or calls
        `resolve_ledger`; quotes and `$var`s between them then cannot hide it.

        ⛔ COMMENTS ARE SKIPPED — ON THE PHYSICAL LINE, BEFORE JOINING (#14969 follow-up
        review, P2 — MEASURED). Grading source TEXT made a red-arm COMMENT over-block: the
        design statement this very change carries (`deliberately NOT resolve_ledger here —
        the failing run IS the alert`) reddened the gate it describes. A comment runs no
        command, so it closes nothing.

        ⛔ BUT BASH DOES NOT CONTINUE A COMMENT ACROSS A TRAILING `\\`, and getting that
        wrong is a FALSE PASS (MEASURED: the first cut of this skip tested the JOINED
        logical line, so
            # bookkeeping: we do NOT resolve the ledger here, see #13192 \\
            resolve_ledger "$drift_title" "closing on a red reading" || true
        joined the comment to the CALL and discarded BOTH — bash runs the call (`LEDGER
        CALLED`), the pin saw nothing, and `origin/main` caught what this head did not).
        A comment line therefore ends a pending join and is emitted on its own, so the
        test is decided on what bash actually executes.

        ⛔ AND AN INLINE TRAILING COMMENT IS **NOT** STRIPPED — IT REDS (#14969 follow-up
        review, cycle 2, P2 — MEASURED, and this is the DELIBERATE side of a trade). An
        earlier cut stripped the text after the first whitespace+`#` so that the red arm's
        own `file` call could carry an inline note. That strip cut INSIDE QUOTED STRINGS
        too, so `note="see #13192"; bash …/auto-file-issue.sh resolve … || true` on the
        RED arm executed the resolve while the pin saw only `note="see` — a FALSE PASS
        introduced by the fix for a false block. A false block is category B; a false
        PASS in a gate is category A. So the strip is GONE: an inline note that names a
        resolve reds the pin (fail-closed, diagnosable — the message quotes the line), and
        the note belongs on its own `#` line above the call.

        ⛔ THE TRADE IS RECORDED, NOT RE-OPENED (#15023 review at `29cf6577`, P2 —
        MEASURED: `echo hi # af_resolve is only called on the green arm` is RED here and
        passed before the quote rule). Direction is over-block, so this is friction
        (category B), never a freed line (category A) — the reviewer's own classification.
        The mechanically correct strip exists now (a `#` that BEGINS A WORD and is
        UNQUOTED starts a comment — bash's own rule, and exactly what `_unquoted_mask`
        answers), so a future cycle CAN close the friction without the false PASS — but
        reversing a recorded decision is a reopen, argued in its own home, not a drive-by
        edit in the lane that is closing false PASSes.

        BOUNDARY OF THIS PIN, STATED SO IT IS NOT READ AS COMPLETE: it is a lexical
        reading of the step, not a bash interpreter. It DOES track quoting, including a
        `$( … )`/backtick substitution's body as CODE and `$'…'`'s escaped quote (see
        `_unquoted_mask`) — that is what closed the `"$(af_resolve …)"` class rather than
        the position rule it replaced. It does NOT evaluate `$var` indirection or
        multi-line bindings. Five classes are therefore NOT covered, and each needs
        deliberate obfuscation rather than an accidental edit:
          · a resolve whose script path is bound on an EARLIER line
            (`s=…auto-file-issue.sh` ⏎ `bash "$s" resolve …`) — disclosed residual;
          · a verb with no literal `resolve`/`af_resolve` token at all (`"${v}olve"`) —
            disclosed residual;
          · a PARAMETRISED wrapper above the guard whose verb arrives as an argument
            (`f() { bash …/auto-file-issue.sh "$1" …; }` ⏎ `f resolve` on the red arm) —
            disclosed residual. The TAINT covers the wrapper that names the resolve in its
            own body; it cannot see one that receives the verb;
          · an executor's script argument with BOTH the path and the verb inside the same
            quotes (`bash "…/auto-file-issue.sh" "resolve" …`) — disclosed residual. The
            measured spelling (a quoted PATH, an unquoted verb — what a lint edit
            produces) IS covered;
          · a `case … in PATTERN)` inside `$( )`: the bare `)` closes the substitution
            body early, so the rest of the outer string reads as prose. Fail-OPEN, stated
            rather than hidden — inert at this head, where every substitution in the step
            is `"$(mktemp)"`.
        A full answer for those is an EXECUTION-based pin (run the red arm against a
        logging stub and assert the ledger titles are never searched), which this diff
        does NOT attempt; the lexical alternative in Python is an AST read of the step
        (`bashlex`, a port of bash's own parser, or `tree-sitter-bash`), which would
        close the first two at the cost of a new dependency. Every entry point named in
        `_mentions_a_ledger_resolve` is measured RED at EVERY command position the file
        exercises — `^`, `;`, `&&`, `||`, `(`, `$(`, `then`, `do`, `!`, `env X=1`, `exec`,
        `eval` and a backtick — and the substrate's own library routes (`af_resolve`,
        `af_main resolve`, `af_close_issue`, see `_mentions_a_ledger_resolve`) are covered
        rather than residual. The residual list above is the class this pin does NOT see.
        """
        lines = _script().splitlines()

        # ONE join, shared by the entry-point scan AND the taint body scan. Re-deriving a
        # body from RAW lines gave the comment rule a second, divergent implementation
        # (`ln.strip().startswith("#")`, the LINE rule), so the wrapper route re-opened the
        # same false pass this scan closes.
        _logical = _step_logical_lines(lines)

        def _logical_lines() -> list[tuple[int, str]]:
            return _logical

        start, end = _green_arm_line_span(lines)

        def _resolve_lines() -> list[tuple[int, str]]:
            """The logical lines carrying a ledger-resolve entry point, with their index.

            ⛔ WHITESPACE IS COLLAPSED BEFORE MATCHING (#14969 review, P3 — MEASURED).
            Joining the continuations alone is NOT enough: the continuation's own
            INDENTATION sits between the script path and the verb, so the joined text
            reads `auto-file-issue.sh` + many spaces + `resolve` and a literal
            `"auto-file-issue.sh resolve"` substring still misses it. Collapsing runs of
            whitespace is what makes the wrapping style un-spellable-around.
            """
            found: list[tuple[int, str]] = []
            for i, text in _logical_lines():
                norm = " ".join(text.split())
                if norm.startswith("#"):
                    continue          # a COMMENT runs no command — see this pin's docstring
                # ⛔ NO INLINE-COMMENT STRIP (#14969 follow-up review, cycle 2, P2 —
                # MEASURED): cutting at the first ` #` also cut inside quoted strings and
                # hid a resolve the step really ran. See the docstring's trade note.
                # ONE token set (module level): `af_resolve` is a route too — see
                # `_mentions_a_ledger_resolve`.
                if (_mentions_a_ledger_resolve(norm)
                        and not norm.startswith("resolve_ledger()")):
                    found.append((i, norm))
            return found

        # ⛔ EXCLUDE EVERY FUNCTION DEFINITION'S OWN BODY, BUT FOLLOW THE TAINT (#14969
        # follow-up review, P2 and cycle 2/3 P3 — THREE FALSE BLOCKS and ONE FALSE PASS
        # measured across the cuts of this pin). A definition resolves nothing until it is
        # CALLED, so its body is not an entry point — but if a name-independent exemption
        # simply DROPS every body, then a wrapper hoisted above the guard and CALLED ON THE
        # RED ARM goes invisible (MEASURED: the previous head red it, the exempt-everything
        # cut certified it at `39 passed` while the step really ran two ledger searches).
        # So the exemption is paired with a TAINT: a function whose body reaches a resolve
        # is a resolve ENTRY POINT too, and a CALL to it outside the guard reds — which also
        # keeps the non-vacuity leg alive for the refactor that MOVES the three calls into
        # a wrapper (its call inside the guard counts).
        defs = _bash_fn_def_spans(lines)

        def _body(a: int, b: int) -> str:
            # ⛔ A COMMENT RUNS NOTHING, SO IT CANNOT TAINT (#15022-side review, P2 —
            # MEASURED): scanning RAW body lines let the design statement this very file
            # carries (`deliberately NOT resolve_ledger here` — the failing run IS the
            # alert) taint a helper that resolves nothing, so a legitimate red-arm call was
            # reported as "a ledger resolve is reachable from a RED reading". BOTH readers
            # of a body go through this — the direct scan below AND the fixpoint's
            # helper-name scan. It reads the SAME `_logical` the entry-point scan reads, so
            # the comment rule has ONE implementation: a second, raw-line copy is how the
            # mid-word `#` false pass came back through the wrapper route.
            return "\n".join(text for i, text in _logical
                             if a <= i <= b
                             and not text.lstrip().startswith("#"))

        def _mentions_resolve(txt: str) -> bool:
            return _mentions_a_ledger_resolve(txt)

        # A body is tainted when it reaches a resolve, directly or through another tainted
        # helper — one fixpoint, so a two-level wrapper is graded the same as a one-level one.
        tainted = {name for name, a, b in defs if _mentions_resolve(_body(a, b))}
        changed = True
        while changed:
            changed = False
            for name, a, b in defs:
                if name in tainted:
                    continue
                body = _body(a, b)
                if any(re.search(rf"(?<![\w-]){re.escape(t)}\b", body) for t in tainted):
                    tainted.add(name)
                    changed = True

        def _calls_a_tainted_helper(norm: str) -> bool:
            # ⛔ NO PARENTHESIS REQUIRED (#14969 follow-up review, cycle 3 P2 — MEASURED):
            # bash calls a no-arg function as a bare word (`resolve_all`), so requiring
            # `name(` left exactly the wrapper-call case this taint exists to catch green.
            return any(re.search(rf"(?<![\w-]){re.escape(t)}\b", norm) is not None
                       for t in tainted)

        def_spans = [(a, b) for _, a, b in defs]

        def _in_a_def(i: int) -> bool:
            return any(a <= i <= b for a, b in def_spans)

        # ⛔ ORDER MATTERS: a DEFINITION BODY IS NEVER AN ENTRY POINT, even when the whole
        # function fits on one line and therefore also carries the resolve token (MEASURED:
        # an `or`-joined predicate let a one-line `resolve_all() { resolve_ledger …; }`
        # above the guard count as an entry point and false-red the inert definition).
        calls: list[tuple[int, str]] = [(i, text) for i, text in _resolve_lines()
                                        if not _in_a_def(i)]
        # …and a CALL to a TAINTED helper IS one, which is what keeps a wrapper hoisted
        # above the guard from hiding a resolve it is CALLED on the red arm to perform.
        calls += [(i, " ".join(text.split())) for i, text in _logical_lines()
                  if not _in_a_def(i)
                  and not " ".join(text.split()).startswith("#")
                  and _calls_a_tainted_helper(" ".join(text.split()))]
        calls = sorted(set(calls))
        inside = [i for i, _ in calls if start < i < end]
        outside = [(i, text) for i, text in calls if not start < i < end]
        assert inside, (
            "NO ledger-resolve entry point sits inside the green arm — the pin would "
            "then pass on a script that resolves the ledger nowhere at all, which is a "
            "different change from the one it grades (#14969 review, non-vacuity)")
        assert not outside, (
            "a ledger resolve is reachable from a RED reading: "
            + ", ".join(f"line {i + 1}: {text.strip()!r}" for i, text in outside)
            + f". The green arm is the `{_GREEN_ARM_GUARD}` block at line {start + 1}..{end + 1}; "
            "bookkeeping OUTSIDE it runs while a MISMATCH is live, so the monitor would "
            "close the ledger issue on the very reading that says the drift is real "
            "(#2140, #13192). The fix lives on the GREEN arm only")


class TestEveryRedArmSpellingTheReviewMeasuredIsRefused:
    """END TO END: each mutant the review MEASURED on the RED arm must red the pin.

    ⛔ WHY THIS EXISTS, AND WHY IT IS NOT A UNIT ROW (#15023 review, P1 — MEASURED).
    Every spelling below was inserted on the shipped step's RED arm (between the green
    arm's `fi` and `body="$(mktemp)"`) and MEASURED GREEN at `29cf6577` — a category-A
    FALSE PASS: the ledger really closed on the reading that says the drift is real,
    while the pin reported the class closed. A unit row on `_mentions_a_ledger_resolve`
    would be a weaker instrument: the earlier `}; <command>` defect proved that a correct
    predicate can still be unreachable from the exemption that consumes it, and a pin's
    own claim is what merges.

    So each row runs the REAL pin against a mutated copy of the step. Non-vacuity is the
    row's subject: on the pre-fix code the pin RETURNS (GREEN) and this test FAILS with
    "DID NOT RAISE"; here it raises the red-arm assertion. The green-arm non-vacuity leg
    is untouched — the mutants are inserted OUTSIDE the guard.
    """

    #: The RED arm begins at the first line FOLLOWING the green arm's closing `fi`.
    ARM_MARKER = '\n          body="$(mktemp)"\n'

    @pytest.mark.parametrize("mutant", [
        # 1. `$( … )` inside double quotes is EXECUTED — read as prose by a flat register.
        'echo "$(af_resolve "$drift_title" "red")"',
        'x="$(af_close_issue 5)"',
        'echo "$(bash .github/scripts/auto-file-issue.sh resolve --title "$drift_title")"',
        'echo "`af_resolve "$drift_title" "red"`"',
        # 2. the executor's FLAG CLUSTER and any PREFIX word.
        "bash -ec 'af_resolve \"$drift_title\" \"red\"'",
        "env bash -c 'af_resolve \"$drift_title\" \"red\"'",
        "X=1 bash -c 'af_resolve \"$drift_title\" \"red\"'",
        # 3. a QUOTED script path with an unquoted verb — what a lint edit produces.
        'bash ".github/scripts/auto-file-issue.sh" resolve --title t --why w',
        "bash '$PWD/.github/scripts/auto-file-issue.sh' resolve --title t --why w",
        # …and the executor spellings that put a word BEFORE the shell.
        "/bin/bash -c 'auto-file-issue.sh resolve --title t --why w'",
        "command eval 'af_resolve \"$t\" \"$w\"'",
        "exec bash -c 'af_resolve \"$t\" \"$w\"'",
    ])
    def test_the_pin_refuses_it(self, mutant, tmp_path, monkeypatch):
        body = WORKFLOW.read_text(encoding="utf-8")
        assert body.count(self.ARM_MARKER) == 1, (
            "the RED arm's start line is not identifiable, so this row cannot say where "
            "it inserted the mutant — the evidence would be about a different line")
        mutated = tmp_path / "consent-key-drift.yml"
        mutated.write_text(
            body.replace(self.ARM_MARKER, f"\n          {mutant}" + self.ARM_MARKER),
            encoding="utf-8")
        monkeypatch.setitem(globals(), "WORKFLOW", mutated)
        with pytest.raises(AssertionError, match="reachable from a RED reading"):
            TestARedReadingStillFailsLoudly().test_no_ledger_resolve_is_reachable_from_a_red_reading()


class TestAFunctionDefinitionIsReadInEverySpellingBashAccepts:
    """The pin's DEFINITION MATCHER, pinned directly — non-vacuity for its P1 fix.

    ⛔ WHY THIS IS A UNIT TEST AND NOT ONLY A MUTANT MEASUREMENT (#14969 cycle 3 P1).
    The false PASS it guards was INVISIBLE to every pin in this file: with the two
    markers loosened back to optional, the whole suite still passes, because the shipped
    step contains no bare-brace GROUP. A gate defect no pin can see must be caught where
    it is made — the matcher — or the next edit that "simplifies" that regex puts the
    ceiling back, and nothing reds.

    MEASURED against the pre-fix matcher, c4362e942c:
    `^(?:function\\s+)?([A-Za-z_]\\w*)\\s*(?:\\(\\s*\\))?\\s*\\{` returned `coproc` /
    `time` / `then` as a function NAME for every brace-group row below, which is exactly
    the exemption that certified a live `coproc { resolve_ledger …; }` as GREEN — so
    those rows FAIL there and pass here.
    """

    #: A brace GROUP starts with a KEYWORD and EXECUTES — it is not a definition, and
    #: exempting its body hides a resolve that really ran on the red arm.
    @pytest.mark.parametrize("header", ["coproc {", "time {", "then {"])
    def test_a_bare_word_brace_group_is_not_a_definition(self, header):
        assert _bash_fn_def_name(header) is None, (
            f"{header!r} is a brace GROUP bash EXECUTES, not a function definition — "
            "reading it as one exempts a body that really runs (a FALSE PASS in this pin)")
        assert _bash_fn_def_at([header, "  resolve_ledger x", "}"], 0) is None

    #: Every header spelling bash accepts, all naming the SAME function.
    @pytest.mark.parametrize("header", [
        "resolve_ledger() {",
        "resolve_ledger () {",
        "function resolve_ledger {",
        "function resolve_ledger() {",
    ])
    def test_every_spelling_bash_accepts_names_the_function(self, header):
        assert _bash_fn_def_name(header) == "resolve_ledger"
        assert _bash_fn_def_at([header, "  echo hi", "}"], 0) == ("resolve_ledger", 0)

    def test_the_opening_brace_may_sit_on_the_next_line(self):
        for header in ("resolve_ledger()", "function resolve_ledger"):
            assert _bash_fn_def_at([header, "{ # why", "}"], 0) == ("resolve_ledger", 1)
            assert _bash_fn_def_at([header, "", "{", "}"], 0) == ("resolve_ledger", 2)

    #: ⛔ A HEADER MAY CARRY A TRAILING COMMENT, AND `function NAME()` IS A SPELLING
    #: (#15023 review, P2 — MEASURED). Both rows below failed on the pre-fix
    #: `_BASH_FN_BRACE_NEXT_RE` (it anchored `\s*$`), and applying either to the SHIPPED
    #: `resolve_ledger` header FAILED 15 pins with a message asserting the step "defines
    #: no `resolve_ledger` shell function in any spelling bash accepts" — a false block
    #: whose text claimed the opposite of what the matcher did.
    @pytest.mark.parametrize("header", [
        "resolve_ledger()  # <stable-title> <why-it-resolved>",
        "function resolve_ledger()",
        "function resolve_ledger  # why",
    ])
    def test_a_header_comment_or_function_parens_still_opens_on_the_next_line(self, header):
        assert _bash_fn_def_at([header, "{"], 0) == ("resolve_ledger", 1)

    #: ⛔ BASH IGNORES A BRACE'S INDENTATION AND ALLOWS `};` / `} # why` (#15023 review, P3
    #: — MEASURED). The strict-indent-only read false-RED both spellings on the
    #: hoist-above-guard artifact this pin exists to PERMIT.
    def test_the_closing_brace_tolerates_indent_and_a_trailing_comment(self):
        for close in ("  }", "    }", "  }  # end", "  };"):
            assert _bash_fn_line_span(
                ["  resolve_ledger() {", "    echo hi", close], "resolve_ledger") == (0, 2)

    #: ⛔ THE ONE-LINE EXEMPTION REQUIRES THE `}` TO END THE LINE (#15023 review, P1 —
    #: MEASURED). `"}" in line` exempted the whole line, so this RED-arm line certified
    #: GREEN while it really resolved the ledger — and `origin/main`'s own pin FAILED it:
    #:     noop() { :; }; resolve_ledger "$drift_title" "…" || true
    def test_code_after_a_one_line_definition_is_not_the_definition(self):
        assert _bash_fn_closes_on_its_own_line("noop() { :; }")
        assert _bash_fn_closes_on_its_own_line("noop() { :; };")
        assert _bash_fn_closes_on_its_own_line("noop() { :; }  # helper")
        assert not _bash_fn_closes_on_its_own_line(
            'noop() { :; }; resolve_ledger "$drift_title" "closing" || true')
        assert not _bash_fn_closes_on_its_own_line(
            "noop() { :; }; bash .github/scripts/auto-file-issue.sh resolve \\\n")
        # ⛔ The tail comes from the MATCHING brace, not from a `endswith("}")` string test
        # (#15023 review, P1). A nested `}` in the body must not read as the close.
        assert _bash_fn_header_tail("noop() { nested() { :; }; }") == ""
        assert _bash_fn_header_tail("noop() {") is None      # closes on a LATER line
        assert _bash_fn_header_tail("noop() { :; }; rm -rf x") == "; rm -rf x"

    #: ⛔ THE EXEMPTION IS DECIDED BY THE HEADER, BEFORE THE CLOSER SEARCH (#15023 review,
    #: P1 — MEASURED). The predicate above was already right and the pin was still GREEN,
    #: because the scan only consulted it when `_bash_fn_close_index` came back EMPTY — and
    #: that never happens: the tolerant arm accepts a `}`-only line at ANY indent, so this
    #: header "closed" 150 lines later and swallowed the resolve on its own line. This test
    #: pins the SCAN, which is the thing that was wrong.
    def test_a_header_carrying_code_gets_no_definition_span(self):
        lines = [
            'noop() { :; }; resolve_ledger "$drift_title" "closing" || true',  # 0 RED arm
            "if [ x = y ]; then",                                              # 1
            "  echo hi",                                                      # 2
            "  }",                                                            # 3 a distant closer
            "fi",                                                             # 4
        ]
        assert _bash_fn_def_spans(lines) == [], (
            "a header carrying CODE after its definition must get NO span — else the "
            "line-based exemption frees the resolve sitting on that same line")
        # …and the legitimate shapes still DO get a span, with the right extent
        assert _bash_fn_def_spans(["noop() { :; }", "echo after"]) == [("noop", 0, 0)]
        assert _bash_fn_def_spans(["f() {", "  echo hi", "}"]) == [("f", 0, 2)]
        assert _bash_fn_def_spans(["f() { # why", "  echo hi", "}"]) == [("f", 0, 2)]

    #: ⛔ `};` CLOSES A DEFINITION; `}; <COMMAND>` DOES NOT (#15023 review, P1 —
    #: MEASURED). `rest.startswith(";")` read `}; close "$drift_title" …` as the close, and
    #: a span INCLUDES its last line — so the real ledger resolve after the `};` was exempted
    #: as "body" and the pin certified GREEN a red reading that closed the ledger (measured:
    #: 59 passed). Bash runs what follows `};`, so only a BARE `;` (optionally + a comment)
    #: may follow the brace.
    def test_a_close_tolerates_a_bare_semicolon_but_not_code_after_it(self):
        for close in ("}", "};", "}  # end", "};", "};  # end"):
            assert _bash_fn_closes_here(close) is True, close
        for not_a_close in ("}; close \"$drift_title\" \"closing\"", "}; echo hi", "}} x"):
            assert _bash_fn_closes_here(not_a_close) is False, not_a_close
        # …and the span that consumes it must not free the code after the brace. The
        # definition's `}` is buried in a line carrying code, so the close is UNREADABLE
        # and the whole body stays graded — no span at all. That is deliberate: an
        # unreadable close must fail CLOSED (the body's resolves are counted, a possible
        # false block), never open (a freed line, i.e. a false PASS in this gate).
        lines = ["close() {", "  echo hi", '}; close "$t" "w"', "echo after"]
        assert _bash_fn_def_spans(lines) == []

    #: ⛔ A LATER `}` MUST NOT RESCUE AN UNREADABLE CLOSE (#15023 review, P1 — MEASURED).
    #: The `[]` above was true for the WRONG REASON: that 4-line fixture simply contained
    #: no other `}`-only line, so an implementation that SKIPPED the code-carrying close and
    #: searched on satisfied it. On the real step there is always another `}` a few lines
    #: down, and the span then reached it and freed the resolve on the true close line —
    #: pin GREEN on the RED arm (MEASURED). This fixture is the discriminating one: add a
    #: later brace-group and the answer must STILL be `[]`.
    def test_a_later_brace_cannot_rescue_an_unreadable_close(self):
        lines = ["close() {", "  echo hi", '}; bash x.sh resolve "$t"',
                 "{", "  :", "}", "echo after"]
        assert _bash_fn_def_spans(lines) == [], (
            "the first brace-starting line IS the definition's close; if it carries code "
            "the close is unreadable and the definition gets NO span — searching past it "
            "reaches an unrelated `}` and frees the code on the real close line")

    #: …and the indent preference it replaced stays behaviourally covered: a uniform
    #: re-indent, a `}` one level DEEPER, and a bare `};` all still close the definition
    #: (that deeper-`}` case is the P2 false block the old tolerant arm existed for).
    @pytest.mark.parametrize("close", ["}", "    }", "  }; ", "  } # end"])
    def test_a_deeper_or_respelled_close_still_ends_the_definition(self, close):
        assert _bash_fn_def_spans(
            ["  resolve_ledger() {", "    echo hi", close]) == [("resolve_ledger", 0, 2)]

    #: ⛔ A GROUP NESTED IN THE BODY DOES NOT CLOSE THE DEFINITION (#15023 review, P2 —
    #: MEASURED). "Bash closes at the first `}` it meets" is FALSE — `bash -e -c 'f() {
    #: {\n echo inner\n }\n echo after\n}\nf'` prints BOTH lines — and a first-brace rule
    #: truncated the span at the group's `}`, so the three arms that EXTRACT the function
    #: got half a function and died with `bash: syntax error: unexpected end of file` (3
    #: failed, 86 passed), on a body edit that changed no behaviour.
    def test_a_nested_group_does_not_end_the_definition(self):
        lines = ["f() {", "  {", "    echo hi", "  }", "  echo after", "}"]
        assert _bash_fn_def_spans(lines) == [("f", 0, 5)]
        assert _bash_fn_line_span(lines, "f") == (0, 5)
        # …and the P1 it replaced is still closed: a depth-0 `}` carrying CODE is
        # unreadable, so the definition gets NO span and its code stays graded.
        assert _bash_fn_def_spans(
            ["f() {", "  echo hi", '}; bash x.sh resolve "$t"', "{", "  :", "}"]) == []

    #: ⛔ A BRACE INSIDE A QUOTE OR A `#` NOTE IS TEXT, NOT A BRACE (#15023 review, P1 —
    #: MEASURED). The first depth walk counted raw characters, so `echo 'a{'` pushed the
    #: real close out of reach and the span swallowed the code AFTER the definition — a
    #: top-level `resolve_ledger …` read as "definition body" and certified GREEN, while
    #: bash keeps the quoted brace inert and RUNS that resolve. The mirror case (a stray
    #: `}`) was already fail-closed; `{` is the INFLATING direction, which is why "never
    #: frees a line" was true of one brace and inverted for the other.
    @pytest.mark.parametrize("body_line", ["  echo 'a{'", '  echo "a{"', "  : # a { note"])
    def test_a_brace_in_a_quote_or_a_comment_moves_no_depth(self, body_line):
        lines = ["f() {", body_line, "}", 'resolve_ledger "$t" "closing" || true', "}"]
        assert _bash_fn_def_spans(lines) == [("f", 0, 2)], (
            "the brace in the body is TEXT: the definition closes at line 3, so the "
            "resolve on line 4 is OUTSIDE it and must be graded — a longer span frees "
            "a resolve bash really runs")

    #: ⛔ `af_resolve` IS A SUPPORTED ROUTE, NOT AN OBFUSCATION (#15023 review, P2 —
    #: MEASURED): the substrate takes library-only sourcing, so this needs no trickery —
    #:     AUTO_FILE_LIB_ONLY=1 source …/auto-file-issue.sh   ⏎   af_resolve …
    #: Neither prior token appears, so the pin certified GREEN (48 passed) while the red
    #: arm really closed the ledger.
    @pytest.mark.parametrize("line", [
        'resolve_ledger "$t" "$w"',
        'af_resolve "$t" "$w"',
        'bash .github/scripts/auto-file-issue.sh resolve --title "$t"',
    ])
    def test_every_entry_point_token_is_recognised(self, line):
        assert _mentions_a_ledger_resolve(line) is True

    #: ⛔ THE PREDICATE IS TOKEN-ONLY ON PURPOSE — COMMENT SKIPPING IS THE CALLER'S JOB
    #: (#15023 review). A `#` line naming `resolve_ledger` is a comment bash never runs, so
    #: it must NOT count as an entry point — but both callers already drop it before the
    #: predicate (`_resolve_lines`' `norm.startswith("#")` and `_body`'s line filter),
    #: which is what the red-arm-comment control measures end to end. Keeping the skip out
    #: of this function is what stops the two readers diverging again.
    @pytest.mark.parametrize("line", [
        "af_have_gh || true",
        'echo "nothing to resolve"',
        "af_note 'a resolve was not needed'",
    ])
    def test_a_non_entry_point_line_is_not_recognised(self, line):
        assert _mentions_a_ledger_resolve(line) is False

    #: ⛔ THE SUBSTRATE'S OTHER LIBRARY ROUTES ARE TOKENS TOO (#15023 review, P2 —
    #: MEASURED at ba0a7380, both certified GREEN): `af_main resolve` is the documented
    #: dispatch (`usage` lists `file|resolve`, and it forwards into `af_resolve`), and
    #: `af_close_issue` IS the close. Both reach through the same library-only sourcing as
    #: `af_resolve`, so neither needs obfuscation.
    @pytest.mark.parametrize("line", [
        'af_main resolve --title "$t" --why "$w"',
        'af_close_issue "$n"',
        'n="$(af_open_issue "$t")"; af_close_issue "$n"',
    ])
    def test_the_substrate_s_other_close_routes_are_recognised(self, line):
        assert _mentions_a_ledger_resolve(line) is True

    #: `af_main file` is the SAFE arm of the same dispatcher and must NOT count, or every
    #: filing line outside the guard would false-red.
    def test_the_safe_arm_of_the_dispatcher_is_not_an_entry_point(self):
        assert _mentions_a_ledger_resolve(
            'af_main file --title "$t" --body-file "$b"') is False

    #: ⛔ A TOKEN IN PROSE OR IN AN ARGUMENT IS NOT A CALL (#15023 review, P3 —
    #: MEASURED: both of these redirected the pin RED on the RED arm, which is mostly
    #: `echo`s, while resolving nothing). The disqualifier is the QUOTE, not the position,
    #: and `af_main` must carry `resolve` as its OWN argument.
    @pytest.mark.parametrize("line", [
        'af_main file --title "resolve the drift when it clears" --body-file /tmp/x',
        'echo "the PATCH is sent by af_close_issue:331, which discards the status" >&2',
        'note="see af_resolve in the substrate"; af_note "$note"',
        'echo "::warning::the ledger could not be resolved — run af_main resolve by hand"',
        'echo "auto-file-issue.sh resolves nothing here"',
    ])
    def test_a_token_in_prose_or_an_argument_is_not_an_entry_point(self, line):
        assert _mentions_a_ledger_resolve(line) is False

    #: ⛔ EVERY COMMAND POSITION COUNTS (#15023 review, P1 — MEASURED: a
    #: character-class position rule lost `then`/`do`/`!`/`env`/`eval`/backtick, and
    #: `then af_resolve …` on the RED arm issued a REAL `state=closed` PATCH while all 89
    #: pins passed). One row per position, each of which FAILS under a position rule.
    @pytest.mark.parametrize("line", [
        'if [ "${VERDICT:-}" = "MISMATCH" ]; then af_resolve "$t" "$w"; fi',
        'for n in 1; do af_close_issue "$n"; done',
        'if ! af_resolve "$t" "$w"; then :; fi',
        'X=1 af_resolve "$t" "$w"',
        'env X=1 af_resolve "$t" "$w"',
        'exec af_resolve "$t" "$w"',
        "eval 'af_resolve $t $w'",
        '_x=`af_resolve "$t" "$w"`',
        'bash -c \'af_resolve "$1" "$2"\' _ "$t" "$w"',
        'then af_close_issue "$n"',
    ])
    def test_every_command_position_is_still_an_entry_point(self, line):
        assert _mentions_a_ledger_resolve(line) is True

    #: ⛔ `$( … )` INSIDE DOUBLE QUOTES IS EXECUTED CODE (#15023 review, P1 — MEASURED,
    #: and a REGRESSION this branch's own quote-only rule introduced). A FLAT quote
    #: register calls everything between the outer `"` prose, so bash really ran the
    #: ledger close while the pin certified GREEN. Differential, not opinion: on
    #: `f22162d1` (the position rule) all four were RED; on `29cf6577` all four GREEN.
    #:   `bash -e -c 'af_resolve(){ echo "LEDGER-CALLED:$1"; }; echo "$(af_resolve d w)"'
    #:   -> LEDGER-CALLED:d`
    @pytest.mark.parametrize("line", [
        'echo "$(af_resolve "$drift_title" "red")"',
        'x="$(af_close_issue 5)"',
        'echo "$(bash .github/scripts/auto-file-issue.sh resolve --title "$drift_title")"',
        'echo "`af_resolve "$t" "$w"`"',
        'echo "done $(af_close_issue "$n")"',
    ])
    def test_a_substitution_inside_double_quotes_is_still_an_entry_point(self, line):
        assert _mentions_a_ledger_resolve(line) is True

    #: …AND THE BODY IS GRADED ONLY UNTIL IT CLOSES (#15023 review, P1). The precision is
    #: the point: prose AFTER the substitution is still inside the SAME quote, so a
    #: line-wide quote-blind widening would false-block every one of these rows. They
    #: FAIL on a `"$( … )" ⇒ grade the whole line` shortcut, which is the cheap fix the
    #: nesting model rejects.
    @pytest.mark.parametrize("line", [
        'echo "$(date): run af_main resolve by hand"',
        'echo "$(date) — af_close_issue is described in the substrate"',
        'msg="ledger checked at $(date); af_resolve was NOT needed"',
    ])
    def test_prose_after_a_substitution_inside_the_same_quote_stays_prose(self, line):
        assert _mentions_a_ledger_resolve(line) is False

    #: ⛔ AN EXECUTOR IS JUDGED BY ITS SHAPE, NOT BY ITS POSITION OR ITS FLAG COUNT
    #: (#15023 review, P1 — MEASURED: SIX spellings certified GREEN at `29cf6577` while
    #: bash really ran the close). `bash -ec` is bash's own flag bundling; `env`/`X=1` and
    #: `/bin/bash` are ordinary prefixes; `command eval`/`exec bash -c` put a WORD where
    #: the old character-class command position expected a punctuation character.
    @pytest.mark.parametrize("line", [
        "bash -ec 'af_resolve $t $w'",
        "bash -lc 'af_resolve $t $w'",
        "env bash -c 'af_resolve $t $w'",
        "X=1 bash -c 'af_resolve $t $w'",
        "/bin/bash -c 'auto-file-issue.sh resolve --title t --why w'",
        "/usr/local/bin/zsh -c 'af_close_issue 5'",
        "dash -c 'af_close_issue 5'",
        "command eval 'af_resolve $t $w'",
        "exec bash -c 'af_resolve $t $w'",
    ])
    def test_an_executor_is_recognised_by_its_shape(self, line):
        assert _mentions_a_ledger_resolve(line) is True

    #: ⛔ A QUOTED SCRIPT PATH DOES NOT HIDE THE VERB (#15023 review, P1 — MEASURED: RED
    #: on `f22162d1`, GREEN on `29cf6577`). Quoting a path is what a shellcheck/vale edit
    #: produces, and bash runs the close either way. The PATH stayed the only qualifier
    #: while the VERB was deliberately quote-blind, so the mirror spelling was invisible.
    @pytest.mark.parametrize("line", [
        'bash ".github/scripts/auto-file-issue.sh" resolve --title t --why w',
        "bash '$PWD/.github/scripts/auto-file-issue.sh' resolve --title t --why w",
    ])
    def test_a_quoted_script_path_does_not_hide_the_verb(self, line):
        assert _mentions_a_ledger_resolve(line) is True

    #: ⛔ AND THE SUBSTRATE'S SAFE ARM MUST NOT BE REDDED BY IT (#15023 review, P1 — the
    #: FALSE BLOCK the first cut of the PATH-or-VERB rule introduced, MEASURED: line 299 of
    #: the shipped step, `bash …/auto-file-issue.sh file --title … --body-file …`, met
    #: "path unquoted" and red the whole pin). The token search is a PRECONDITION, not a
    #: replacement: no `resolve` on the line means no call to resolve.
    @pytest.mark.parametrize("line", [
        'bash .github/scripts/auto-file-issue.sh file --title "$title" --body-file "$b"',
        'bash ".github/scripts/auto-file-issue.sh" file --title "$title"',
        'echo "auto-file-issue.sh: the resolve path is documented"',
    ])
    def test_the_safe_arm_and_its_prose_are_not_entry_points(self, line):
        assert _mentions_a_ledger_resolve(line) is False

    #: ⛔ `$'…'` IS ITS OWN FRAME AND `\'` IS ESCAPED INSIDE IT (#15023 review, P2 —
    #: MEASURED direction stated). Under the single-quote rule the `\'` CLOSED the string,
    #: so a resolve after it was read as prose (a FALSE PASS); the mirror spelling — a
    #: genuine comment after `` x=$'it\'s' `` — was joined and red (a false block).
    def test_an_ansi_c_string_does_not_leak_its_escaped_quote(self):
        assert _mentions_a_ledger_resolve(
            "x=$'a\\'b' ; af_resolve \"$t\" \"$w\"") is True
        assert _mentions_a_ledger_resolve("echo $'run af_resolve later'") is False

    #: ⛔ A REJECTED CLOSE MUST STOP THE SCAN (#15023 review, P1 — MEASURED).
    #: `_bash_fn_closes_here` refuses `}; <command>`, but the tolerant closer search kept
    #: looking and adopted the NEXT `}`-closing line, so the span covered the rejected line
    #: and freed its code (80 passed over a live red-arm resolve):
    #:     noop() { :; };
    #:     bash .github/scripts/auto-file-issue.sh resolve …
    #:     { echo "a group"
    #:     }
    def test_a_rejected_close_yields_no_span_rather_than_a_later_one(self):
        lines = [
            "noop() {",
            "  : ;",
            '}; bash .github/scripts/auto-file-issue.sh resolve --title x',
            '{ echo "a group"',
            '}',
        ]
        assert _bash_fn_def_spans(lines) == []

    #: ⛔ A `\`-CONTINUED HEADER IS A SPELLING BASH ACCEPTS (#15023 review, P3 —
    #: MEASURED at ba0a7380: 4 pins failed with "the step defines no `resolve_ledger`
    #: shell function in any spelling bash accepts"). The regex anchored
    #: `\s*(?:#.*)?$`, so `resolve_ledger() \` ⏎ `{ …` was unmatched — while the step
    #: plainly defines it, and uses `\`-continuations on nearly every long line.
    def test_a_continued_header_still_opens_the_definition(self):
        assert _bash_fn_def_at(["resolve_ledger() \\", "  { # why"], 0) == (
            "resolve_ledger", 1)

    #: An unreadable definition must raise an ASSERTION that names what it looked for,
    #: never a bare `StopIteration` — the traceback-blames-the-test shape this helper
    #: exists to remove.
    def test_an_unreadable_definition_raises_a_named_assertion(self):
        with pytest.raises(AssertionError, match="no closing"):
            _bash_fn_line_span(["resolve_ledger() {", "  echo hi"], "resolve_ledger")
        with pytest.raises(AssertionError, match="no `nope`"):
            _bash_fn_line_span(["resolve_ledger() {", "}"], "nope")


class TestTheStepScanIsReadLikeBash:
    r"""The pin's TWO SCANS pinned directly — the `\`-join and the green-arm extent.

    ⛔ WHY THESE ARE UNIT TESTS AND NOT ONLY MUTANT MEASUREMENTS. Both defects below
    were INVISIBLE to every pin in this file against the shipped artifact: the step
    contains no intra-token split and exactly one indent-0 `fi`, so the whole file
    stayed green while each scan could be defeated by a semantics-free respelling of
    the step. A gate defect no pin can see has to be pinned where it is made.

    MEASURED against the pre-fix scans:
      · `ln.rstrip()[:-1] + " "` — `resolve_\` ⏎ `ledger "$t"` read as `resolve_ ledger`
        while bash ran the resolve (sentinel + 2 `search/issues` calls vs 1); GREEN.
      · `lines[j].strip() == "fi"` — `fi # green arm` was skipped and the search latched
        onto the NEXT `fi` at the guard's indent, stretching the green arm over the RED
        arm; the red-arm pin reported GREEN and the file reported 48 passed.
    """

    def test_a_backslash_newline_pair_is_deleted_not_replaced_by_a_space(self):
        joined = _step_logical_lines(["ra_\\", "ledger x"])
        assert len(joined) == 1
        assert joined[0] == (0, "ra_ledger x"), (
            "bash deletes the backslash-newline PAIR; inserting a space turns "
            "`ra_ledger` into `ra_ ledger` and hides an intra-token split of the verb")

    def test_the_wrapping_space_before_the_backslash_is_kept(self):
        joined = _step_logical_lines(["bash x.sh resolve \\", "  --title t"])
        assert len(joined) == 1
        assert " ".join(joined[0][1].split()) == "bash x.sh resolve --title t", (
            "the harness wraps as `… resolve \\` — the space sits BEFORE the backslash "
            "and must survive, or the ordinary wrapped call stops being detected")

    def test_a_backslash_followed_by_spaces_does_not_continue(self):
        joined = _step_logical_lines(["bash x.sh resolve\\   ", "echo hi"])
        assert len(joined) == 2, (
            "bash continues ONLY on a `\\` that is the last character on the line; with "
            "trailing spaces the backslash escapes a SPACE, so the command ends here")

    def test_a_comment_does_not_swallow_the_next_physical_line(self):
        joined = _step_logical_lines(["# note \\", "resolve_ledger x"])
        assert len(joined) == 2, (
            "a bash comment ends at its own line even with a trailing `\\`, so the line "
            "below it is a real command and must not be discarded with the comment")

    def test_the_guard_closes_on_a_fi_carrying_a_comment_or_semicolon(self):
        for terminator in ("fi", "fi;", "fi # green arm", "fi ; # done"):
            start, end = _green_arm_line_span(
                ['if [ "${RC:-}" = "0" ]; then', "  echo ok", terminator, "echo red"])
            assert (start, end) == (0, 2), (
                f"`{terminator}` ends the green arm; skipping it latches onto a later "
                "`fi` and certifies a red-arm resolve as inside the guard")

    def test_two_candidate_fi_lines_make_the_block_UNREADABLE_not_a_tie(self):
        with pytest.raises(AssertionError, match="exactly ONE `fi`"):
            _green_arm_line_span(['if [ "${RC:-}" = "0" ]; then', "fi", "fi"])
        with pytest.raises(AssertionError, match="exactly ONE `fi`"):
            _green_arm_line_span(
                ['if [ "${RC:-}" = "0" ]; then', "fi # a", "fi"])

    def test_a_fi_that_does_not_parse_is_an_assertion_not_a_skip(self):
        with pytest.raises(AssertionError, match="does not parse"):
            _green_arm_line_span(['if [ "${RC:-}" = "0" ]; then', "fi && echo oops"])

    def test_a_hash_glued_mid_word_is_NOT_a_comment(self):
        r"""A deleted backslash-newline glues the `#` onto the previous WORD.

        GNU Bash Reference Manual §3.1.3: a word BEGINS at the start of a line, after
        unquoted whitespace, or after an operator. `_t=1\` ⏎ `#; … resolve …` therefore
        has no comment at all — bash runs the resolve. Reading the line as a comment
        dropped it and the pin reported GREEN (MEASURED; `origin/main` caught it).
        """
        joined = _step_logical_lines(["x=1\\", "#; resolve_ledger t"])
        assert len(joined) == 1, (
            "the `\\`-newline pair is DELETED, so `#` lands immediately after `x=1` — it "
            "begins no word, so bash does not treat the line as a comment and must not "
            "be discarded here")
        assert joined[0] == (0, "x=1#; resolve_ledger t")

    def test_a_hash_after_whitespace_is_a_comment(self):
        r"""The control: `#` after a SPACE does begin a word, so the line is a comment."""
        joined = _step_logical_lines(["x=1 \\", "#; resolve_ledger t"])
        assert len(joined) == 2, (
            "a `#` after unquoted whitespace begins a word, so it IS a comment and must "
            "stay its own line — over-joining here would over-red a genuine comment")

    @pytest.mark.parametrize("pending, label", [
        ('echo "x ', "a space INSIDE an open double quote"),
        ("_t=1{", "`{` — not a metacharacter (§2)"),
        ("_t=1\\ ", "a space ESCAPED by a backslash"),
    ])
    def test_a_hash_after_a_NON_boundary_is_not_a_comment(self, pending, label):
        r"""`#` begins a word only after UNQUOTED whitespace or an operator.

        GNU Bash Reference Manual §2 lists the metacharacters — space, tab, newline,
        `|`, `&`, `;`, `(`, `)`, `<`, `>` — so `{` is not one; and §3.1.3 says *unquoted*
        whitespace, so neither a quoted nor a backslash-escaped space ends a word. In all
        three cases bash RUNS the rest of the line (verified in a real shell), so treating
        it as a comment drops a live red-arm resolve — a FALSE PASS.
        """
        joined = _step_logical_lines([pending + "\\", "#; resolve_ledger t"])
        assert len(joined) == 1, (
            f"{label}: bash reads the `#` mid-word, so the line is CODE and must be "
            "joined — discarding it hides a resolve the shell really runs")
        assert joined[0][1].endswith("#; resolve_ledger t")

    @pytest.mark.parametrize("pending, label", [
        ("echo hi ", "unquoted whitespace"),
        ("(echo hi)", "`)` — a metacharacter"),
    ])
    def test_a_hash_after_a_REAL_boundary_is_a_comment(self, pending, label):
        r"""The control: these DO begin a word, so the line is a comment (no over-RED)."""
        joined = _step_logical_lines([pending + "\\", "#; resolve_ledger t"])
        assert len(joined) == 2, (
            f"{label}: a `#` after this begins a word, so it IS a comment and must stay "
            "its own line — joining it would over-RED a genuine comment")

    #: ⛔ A `)` THAT CLOSES A SUBSTITUTION IS WORD-CONTINUING (#15023 review, P1 —
    #: MEASURED). `_METACHAR_AFTER` carries `)` so the bare-subshell control above reads
    #: as a comment — correct — but `$( )`, `$(( ))`, `<( )` and `>( )` continue the word,
    #: so bash GLUES the `#` and runs the rest (`bash -e -c 'echo $(date)\<NL>#; printf
    #: RAN'` prints "…2026#" then "RAN"). Without paren state the pin dropped the line and
    #: certified GREEN a red-arm ledger resolve — measured, with a recording `gh` stub
    #: showing the real search on the red arm.
    @pytest.mark.parametrize("pending, label", [
        ("echo $(date)", "`)` closing a command substitution"),
        ("x=$((1))", "`)` closing an arithmetic expansion"),
        ("cat <(ls)", "`)` closing a process substitution"),
    ])
    def test_a_hash_after_a_SUBSTITUTION_CLOSE_is_not_a_comment(self, pending, label):
        joined = _step_logical_lines([pending + "\\", "#; resolve_ledger t"])
        assert len(joined) == 1, (
            f"{label} continues the word, so bash does not read the `#` as a comment and "
            "the rest of the line RUNS — discarding it hides a live red-arm resolve")
        assert joined[0][1].endswith("#; resolve_ledger t")

    #: ⛔ A `#` INSIDE A QUOTE OPENED ON AN EARLIER LINE IS NOT A COMMENT (#15023 review,
    #: P1 — MEASURED). `bash -e -c 'echo "x` ⏎ `# "; echo RAN'` prints `x`, `# `, `RAN`. The
    #: scan only carried the quote state across `\`-continuations, so the second physical
    #: line was read alone — `#` at its start, treated as a comment, and the resolve after
    #: the closing quote never graded (measured GREEN on the red arm).
    @pytest.mark.parametrize("opener, closer", [
        ('say="ledger state:', '# ";'),
        ("say='ledger state:", "# ';"),
    ])
    def test_a_hash_inside_a_cross_line_quote_is_not_a_comment(self, opener, closer):
        joined = _step_logical_lines(
            [opener, "  " + closer + " resolve_ledger t"])
        assert len(joined) == 1, (
            "an open quote carries the line break, so these are ONE logical line — read "
            "separately, the `#` looked like a comment and the resolve was never graded")
        assert "resolve_ledger t" in joined[0][1]
        assert joined[0][0] == 0, "the logical line must still name the line it BEGAN on"
