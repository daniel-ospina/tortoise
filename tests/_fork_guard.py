"""#15408's fork-PR skip guard — ONE definition for every pin that reads a job's `if:`.

WHY A SHARED MODULE
-------------------
The guard is a property of nearly every `pull_request`-reachable job now, and four separate
pins read those `if:` values to grade a DIFFERENT contract: that a leg is diff-gated, that it is
unconditional, that its own gate was ANDed into rather than substituted, that it carries no
event filter. None of those contracts is about the fork guard — it skips FORK PRs only, and a
member PR (184 of the last 186 landings) satisfies its first arm, so the predicate underneath
alone decides. A pin that compared the raw string would red a correct change; a pin that simply
stopped reading `if:` would stop grading the contract it exists for. So the stripping lives
here, once, and every caller says which contract it is grading.

⛔ THE `github.event_name != 'pull_request' ||` ARM IS LOAD-BEARING. Without it, `push` /
`schedule` / `workflow_dispatch` / `workflow_call` runs carry no `pull_request` payload, so
`head.repo.full_name` is empty, the fork comparison is false, and the job would be skipped on
MAIN — silently off everywhere while the file still reads as if it runs. `is_guard` therefore
requires BOTH arms, with the `||` part of the first one.
"""

from __future__ import annotations

import re

#: The two arms a guard must carry, spelled exactly. Normalised whitespace, so the YAML's folded
#: `>-` and a single-line `if:` compare equal — the spelling is the contract, because both arms
#: are expressions GitHub evaluates, not prose.
GUARD_ARMS = (
    "github.event_name != 'pull_request' ||",
    "github.event.pull_request.head.repo.full_name == github.repository",
)

#: The bare core and the parenthesised form. The workflows carry BOTH: a fresh guard is a folded
#: block (bare), an ANDed one is `(existing) && (guard)`, and a job with no other gate may carry
#: either. Stripping all of them yields the job's GATING core.
FORK_GUARD_CORE = (
    "github.event_name != 'pull_request' || "
    "github.event.pull_request.head.repo.full_name == github.repository"
)
FORK_GUARD = f"({FORK_GUARD_CORE})"
SPELLINGS = (f" && {FORK_GUARD}", f" && {FORK_GUARD_CORE}", FORK_GUARD, FORK_GUARD_CORE)

_EVENT_ARM = re.compile(r"github\.event_name\s*(!=|==)\s*'([^']*)'")

#: A NEGATED guard (`!(…)` / `! (…)`) runs on the FORK PRs only — the exact inverse of what the
#: guard means — so `is_guard` must refuse it. The `!` is the only operator that can appear here
#: without a second operand.
_NEGATED_GUARD = re.compile(r"!\s*[(\s]*" + re.escape(GUARD_ARMS[0]))


def normalise(predicate: object) -> str:
    """Whitespace-fold an `if:` value so a folded scalar and a one-liner compare equal.

    Double quotes are folded to single ones. GitHub treats the two spellings identically, and
    the OTHER two readers of this guard (`.github/scripts/check-required-set.py`,
    `tools/mergify_config_guard.py`) both already accept `['\"]` — so without this, a guard
    written with double quotes is a guard to them and an UNGUARDED job to this file, which reds
    the scan and tells the author to add a guard they already have.
    """
    return re.sub(r"\s+", " ", str(predicate or "").replace('"', "'")).strip()


def is_guard(predicate: object) -> bool:
    """True only when BOTH arms are present, POSITIVELY — see the module docstring.

    A substring test alone accepted the guard's NEGATION: `!(<guard>)` runs on exactly the fork
    PRs the guard exists to skip, and it contains both arms, so it certified a job whose pool
    exposure is the inverse of the one this file measures (`test_a_guard_with_a_swapped_operator
    _does_not_count` shows the same class was already meant to be refused).
    """
    # …and it must be a top-level CONJUNCT, not a disjunct (and not nested inside one):
    # `if: needs.x == 'true' || (<guard>)` still runs the job on a fork PR whose left arm
    # holds, so it is not a guard. `guard_is_a_conjunct` is the ONE implementation; the
    # position pin in `tests/test_fork_pr_pool_guard.py` calls the same function, so this
    # detector and the pin cannot drift apart.
    return guard_is_a_conjunct(predicate)


def gates_a_mergeable_pr(job: dict) -> bool:
    """Does this JOB's `if:` gate it on something OTHER than #15408's fork guard?

    The pins that assert a REQUIRED job is unconditional (`docs`, `license-surface`,
    `pricing-artifact`, `test-isolation`, the capstone's `changes`) all ask this question, and
    each one used to spell it as a key-presence test (`"if" not in job`) before the guard made
    that too strict. Re-spelling it as `not without_fork_guard(job.get("if"))` silently moved the
    boundary the other way: `without_fork_guard` maps EVERY falsy input to `""`, so
    `if: false`, `if: 0`, `if: ''` and an explicit `if:` (YAML null) — all of which SKIP the job —
    read as "ungated" and a disabled required context passed.

    Key presence is therefore checked FIRST, and only a STRING can be a guard. Anything that is
    not ``None`` and strips to nothing is a gate; so is any non-empty remainder.
    """
    if "if" not in job:
        return False
    expr = job["if"]
    if not isinstance(expr, str):
        return True  # None / false / 0 / true: not the guard, so it gates the job
    if not expr.strip():
        return True  # `if:` with an empty value SKIPS the job, exactly like `if: false`
    return bool(without_fork_guard(expr))


def has_top_level_or(text: str) -> bool:
    """True iff `text` contains an `||` that is NOT inside parentheses.

    The difference between a guard ANDed into a predicate (`(A || B) && guard` — safe)
    and one that is merely a DISJUNCT of it (`A || guard` — a fork PR whose `A` holds
    still runs the job). Depth-tracked, because `&&` binds tighter than `||`.
    """
    depth = 0
    for index, char in enumerate(text):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "|" and depth == 0 and text[index : index + 2] == "||":
            return True
    return False


def _depth_at(text: str, index: int) -> int:
    """Paren depth at `index` (0 = top level)."""
    depth = 0
    for char in text[:index]:
        depth += (char == "(") - (char == ")")
    return depth


def guard_is_a_conjunct(predicate: object) -> bool:
    """Is the guard present AND in a position where it can actually subtract fork PRs?

    THE ONE IMPLEMENTATION of that rule — `is_guard` and
    `tests/test_fork_pr_pool_guard.py`'s position pin both call it, because a second copy is how
    one edit becomes two stale expectations. `has_top_level_or` alone is not enough: it walks
    depth, so a guard INSIDE a nested disjunction (`needs.x && (needs.y || (guard))`) is invisible
    to it while a fork PR whose `needs.y` holds still runs the job. So the guard's own SPAN is
    graded: everything after it must be empty (or closing parens), the separator before it must
    be a top-level `&&`, and the operand it is ANDed to must not itself be a bare disjunction.
    """
    text = normalise(predicate)
    # ⛔ A `${{ … }}` WRAPPER IS SPELLING, NOT STRUCTURE (#15408 review). Unwrapped here
    # because the wrapper's trailing `}}` otherwise reads as "something follows the guard",
    # so `${{ always() && (G) }}` — the same predicate as `always() && (G)` — was refused as
    # unguarded and red the scan, telling the author to add a guard they already had. That is
    # the exact false red `normalise`'s double-quote rule exists to prevent, one spelling over.
    text = re.sub(r"^\$\{\{\s*|\s*\}\}$", "", text).strip()
    if _NEGATED_GUARD.search(text):
        return False
    if not all(arm in text for arm in GUARD_ARMS):
        return False
    pattern = FORK_GUARD if FORK_GUARD in text else FORK_GUARD_CORE
    at = text.find(pattern)
    if at == -1:
        # Both arms present but no contiguous spelling (the two arms separated by another
        # operand): not a guard. Reachable, so no coverage exclusion here.
        return False
    before = text[:at].rstrip()
    after = text[at + len(pattern):].strip()
    # Both ends are graded: the guard is a conjunct when a top-level `&&` (or nothing) separates
    # it from what is left on EITHER side. `guard && X` is as valid as `X && guard`, and the two
    # shipped readers accept both — refusing the first would tell an author to add a guard the
    # job already carries.
    left, right = before, after.rstrip(")").strip()
    for side in (left, right):
        if side and not side.endswith("&&") and not side.startswith("&&"):
            return False
    if left and not left.endswith("&&"):
        return False
    if right and not right.startswith("&&"):
        return False
    operand = (left[:-2] if left else "") + " " + (right[2:] if right else "")
    operand = operand.strip()
    if not operand:
        return True  # guard-only
    if _depth_at(text, at) != _depth_at(text, len(left) - 2 if left else 0):
        return False  # the `&&` is inside a group: the guard is nested, not top level
    return not has_top_level_or(operand)


def _unwrap_parens(text: str) -> str:
    """Strip one FULLY-ENCLOSING paren pair at a time (`((A))` -> `A`).

    A pair encloses only when its depth returns to 0 at the LAST character, so
    `(A) || (B)` is left alone instead of being mangled into `A) || (B`. The
    `startswith`/`endswith` test this replaces corrupted every such predicate; it was
    latent only because the callers that matter fail closed on the result.
    """
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for index, char in enumerate(text):
            depth += (char == "(") - (char == ")")
            if depth == 0 and index != len(text) - 1:
                return text
        text = text[1:-1].strip()
    return text


def _strip_guard(text: str) -> str:
    """Remove every guard spelling from an already-normalised predicate, parens intact.

    A guard that OPENS the predicate (`(guard) && X`) strips to `&& X`, so a dangling operator
    is removed — otherwise the documented "the GATING semantics under it" contract returns a
    fragment that is not a predicate at all.
    """
    for spelling in SPELLINGS:
        text = text.replace(normalise(spelling), "")
    text = text.strip()
    for operator in ("&&", "||"):
        while text.startswith(operator):
            text = text[len(operator):].strip()
        while text.endswith(operator):
            text = text[: -len(operator)].strip()
    return text


def without_fork_guard(condition: object) -> str:
    """A job's `if:` with the fork guard stripped — the GATING semantics under it.

    A guard-only predicate strips to `""`: the job is ungated on every event it can run.
    """
    return _unwrap_parens(_strip_guard(normalise(condition)))


def _split_top_level(text: str, operator: str) -> list[str]:
    """Split on `operator` at paren depth 0 — a `||` inside a group is one operand."""
    parts, depth, start = [], 0, 0
    index = 0
    while index < len(text):
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and text.startswith(operator, index):
            parts.append(text[start:index])
            index += len(operator)
            start = index
            continue
        index += 1
    parts.append(text[start:])
    return [part.strip() for part in parts]


def _excludes_pull_request(text: str) -> bool:
    """Does this operand carry an `event_name == '<a non-PR event>'` CONJUNCT?

    A conjunct that is false on a `pull_request` event makes its whole `&&` chain unreachable
    from a PR — which is why `always() && github.event_name == 'push'` is push-only while
    `github.event_name == 'push' || needs.x == 'true'` is not.
    """
    return any(
        operator == "==" and literal != "pull_request" and _depth_at(text, match.start()) == 0
        for match in _EVENT_ARM.finditer(text)
        for operator, literal in [match.groups()]
    )


def _never_on_pull_request(text: str) -> bool:
    """Can this predicate NEVER be true on a `pull_request` event?

    Recursive over the two operators, because a parenthesised conjunct excludes PRs just as
    firmly as a bare one: `always() && (event_name == 'push')` is push-only. A `&&` chain is
    unreachable if ANY operand is; a `||` chain only if EVERY operand is. Anything else (a
    `needs:` output, a `contains()`) is unknown, and unknown means REACHABLE — the conservative
    direction, since excluding a job from the scan is what hides fork code from it.
    """
    text = _unwrap_parens(text)
    disjuncts = _split_top_level(text, "||")
    if len(disjuncts) > 1:
        return all(_never_on_pull_request(part) for part in disjuncts)
    conjuncts = _split_top_level(text, "&&")
    if len(conjuncts) > 1:
        return any(_never_on_pull_request(part) for part in conjuncts)
    return _excludes_pull_request(text)


def admits_pull_request(condition: object) -> bool:
    """Can a `pull_request` event satisfy this predicate, by its own `event_name` arms?

    Call it on `without_fork_guard(condition)`: the guard exists precisely so a MEMBER PR still
    reaches the job, so reading its `event_name != 'pull_request'` arm directly would exclude
    every job the guard was just added to.

    ⛔ THE DEFAULT IS "REACHABLE", and it has to be. The only way to prove a job never sees a
    `pull_request` is to show that EVERY top-level disjunct carries an event comparison that is
    false on a PR: `github.event_name == 'push'` qualifies, and so does
    `always() && github.event_name == 'push'` (the comparison is a conjunct, so the operand is
    dead for PRs). A disjunct with NO such arm is one we cannot bound — a `needs:` output, a
    `contains()`, anything — and a PR may well satisfy it, so it counts as reachable. Reading a
    bare arm as the whole story instead dropped such jobs from the population entirely, and the
    scan then reported a clean bill over a job it had stopped seeing. The population floor only
    guards SHRINKAGE, so nothing would have caught it. `!=` arms are also read as reachable,
    which is the same conservative direction.
    """
    text = normalise(condition)
    arms = _EVENT_ARM.findall(text)
    if not arms:
        return True
    if any((literal != "pull_request") if operator == "!=" else (literal == "pull_request")
           for operator, literal in arms):
        return True
    return not _never_on_pull_request(text)
