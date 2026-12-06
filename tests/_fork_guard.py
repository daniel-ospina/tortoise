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
    """Whitespace-fold an `if:` value so a folded scalar and a one-liner compare equal."""
    return re.sub(r"\s+", " ", str(predicate or "")).strip()


def is_guard(predicate: object) -> bool:
    """True only when BOTH arms are present, POSITIVELY — see the module docstring.

    A substring test alone accepted the guard's NEGATION: `!(<guard>)` runs on exactly the fork
    PRs the guard exists to skip, and it contains both arms, so it certified a job whose pool
    exposure is the inverse of the one this file measures (`test_a_guard_with_a_swapped_operator
    _does_not_count` shows the same class was already meant to be refused).
    """
    text = normalise(predicate)
    if _NEGATED_GUARD.search(text):
        return False
    return all(arm in text for arm in GUARD_ARMS)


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


def without_fork_guard(condition: object) -> str:
    """A job's `if:` with the fork guard stripped — the GATING semantics under it.

    A guard-only predicate strips to `""`: the job is ungated on every event it can run.
    """
    text = normalise(condition)
    for spelling in SPELLINGS:
        text = text.replace(normalise(spelling), "")
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    return text


def admits_pull_request(condition: object) -> bool:
    """Can a `pull_request` event satisfy this predicate, by its own `event_name` arms?

    Call it on `without_fork_guard(condition)`: the guard exists precisely so a MEMBER PR still
    reaches the job, so reading its `event_name != 'pull_request'` arm directly would exclude
    every job the guard was just added to.
    """
    text = normalise(condition)
    arms = _EVENT_ARM.findall(text)
    if not arms:
        return True
    for operator, literal in arms:
        if (literal != "pull_request") if operator == "!=" else (literal == "pull_request"):
            return True
    return False
