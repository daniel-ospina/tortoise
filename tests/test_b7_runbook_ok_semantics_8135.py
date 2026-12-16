"""Hermetic doc↔code pin: the B7 operator runbook's meaning of `status == "ok"`.

`docs/runbook/b7-activation-scorecard.md` is the live home of the claim an
operator acts on when they read `recall_attempted` — `mcp_tool_call.status ==
"ok"`. It was maintained in lockstep with that metric as recently as #3675
(commit f16e088da on this exact file), so it is not a historical record.

#8135 changed what an `ok` row EXCLUDES: a failure `_safe` swallowed is recorded
`status: "exec_error"` / `error_kind: "safe_error"` instead of `ok`. The runbook
kept teaching the pre-#8135 meaning ("only that the tool did not raise"), which
is false for that class. It has now drifted twice — the #8135 fix corrected it
once — so the correction is pinned by a test rather than by a comment.

⛔ WHY THIS FILE IS SMALL AND SEPARATE (review P1, two reviews). The pin used to
live in `tests/test_activation_scorecard.py`, which is registered on `api` and
`core` only. `docs/` is in `NON_PYTHON_PREFIXES` and
`docs/runbook/b7-activation-scorecard.md` matches no `SOURCE_PATTERNS` entry, so
a runbook-only diff filters to `changed == []` and takes `select()`'s docs-only
early return — tier1 ONLY. Registered there but not in `tier1`, the pin was
asleep on the ONE change that can break it: the pre-#8135 sentence could be
re-introduced in a docs-only PR and merge green. Same shape and same remedy as
#8614's `test_fly_secret_drift.py` (`docs/infra-runbook.md`; those runbook pins
were retired by `#14948`) and #8701's
`test_cross_subdomain_cookie_sync.py` — a fast, no-DB file scan, so `tier1` is
the correct lane.

The selection half is pinned by
`tests/test_ci_selection.py::test_b7_runbook_ok_semantics_gate_runs_on_a_runbook_only_diff`
and by the `test_docs_scanning_gates_stay_in_tier1` name list; this file holds
only the prose assertion, so a docs-only PR pays ~0.1s for it.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNBOOK = REPO_ROOT / "docs" / "runbook" / "b7-activation-scorecard.md"

# The pre-#8135 wording. Anchored on the two halves that make it false: the
# "only" reduction and the sole "did not raise" definition. Asserted ABSENT.
STALE_CLAIM = 'means only that the tool did not raise'

# The corrected definition, both halves. Asserted PRESENT.
CORRECTED_CLAIM = 'means only that the dispatch neither raised nor returned a failure `_safe` swallowed'

# The #9084 boundary, asserted as the CLAUSE rather than as a bare "#9084"
# substring: a `#9084` mention anywhere in the file would satisfy a substring
# check while the plain-dict clause it stands for was deleted (review P3).
#
# ⚠️ REVERSED when #9084 landed. While #9084 was open this clause was asserted
# PRESENT ("one failure class does still read `ok`"); the issue closed that
# class on the producers, so the same sentence is now STALE and is asserted
# ABSENT — an operator who read it would filter on `status` to find "the rows
# that still read ok" and believe the filter was complete.
STALE_PLAIN_DICT_CLAIM = 'a tool-level refusal returned as a **plain dict**'

# The post-#9084 statement, asserted PRESENT.
CLOSED_REFUSAL_CLAIM = ('since #9084 a tool-level refusal is answered as an '
                       '`_SafeError` and recorded')

# ⚠️ "CLOSED" alone is an over-read, and the first version of this pin froze it
# as REQUIRED text while three producer shapes were still open. The two shapes
# that survive BY DESIGN are named, and pinned PRESENT, so the closure claim
# cannot be restated without them: an `error` key is not by itself a refusal
# (a domain answer carries one on purpose), and the seam only reads two levels
# deep (a payload nested under a section is not classified).
RESIDUAL_DOMAIN_ANSWER = 'a domain answer that carries an `error` key on purpose'
#: ⚠️ RE-STATED when #11153 landed. It used to be pinned as "a refusal buried
#: deeper than the seam reads (`tortoise_overview()` with no `section` nests each
#: section's payload one level down)" — true while EVERY orientation outage nested.
#: Since #11153 a TOTAL outage returns the refusal at the payload's top level (and
#: ships `isError: true`), so only a PARTIAL summary still nests. The pin moves with
#: the fact, in BOTH halves: the narrowed clause is required PRESENT, and the claim
#: that a total outage still nests is required ABSENT — an operator who read the old
#: sentence would filter on `status` for orientation outages that no longer read `ok`.
RESIDUAL_NESTED_REFUSAL = 'a PARTIAL summary of `tortoise_graph_overview()` with no `section`'
STALE_TOTAL_OUTAGE_NESTING = 'a refusal buried deeper than the seam reads'
#: What the gate actually scans — pinned so the doc cannot claim a narrower
#: denominator than the one that holds the class shut.
GATE_SCOPE_CLAIM = 'a gate on the producers (not a `status` filter) keeps it closed'
#: The gate's MATCHED SHAPE, pinned PRESENT: "CLOSED" is true of a refusal
#: carrying an `error` key (or returned as an `_SafeError`). A refusal answered
#: with a KEYLESS plain dict is invisible to the gate AND to a `status` filter,
#: so the operator text has to name that boundary — otherwise the next keyless
#: producer re-opens #9084 under a green pin (#9609 review, 07be54534).
GATE_MATCHED_SHAPE = 'refusal answered with a KEYLESS plain dict'


def _flat_runbook() -> str:
    """The runbook with prose whitespace collapsed.

    The file is hard-wrapped, so a reflow must neither fail the pin nor let a
    stale clause hide inside a line break.
    """
    return " ".join(RUNBOOK.read_text().split())


def test_the_runbook_states_the_meaning_of_ok_the_emitter_has() -> None:
    """The runbook teaches the post-#8135 meaning of `ok`, not the old one.

    Fails on the pre-fix runbook (the stale sentence is still there) and on a
    partial correction (either half of the corrected definition missing, or the
    #9084 boundary dropped — an operator who filters on `status` would then read
    the filter as complete).
    """
    flat = _flat_runbook()

    assert STALE_CLAIM not in flat, (
        "the runbook still teaches the PRE-#8135 meaning of `status == ok` "
        "(\"means only that the tool did not raise\"); since #8135 an `ok` row "
        "also excludes a failure `_safe` swallowed (#8135)"
    )
    assert CORRECTED_CLAIM in flat, (
        "the runbook must state that `ok` means the dispatch NEITHER raised NOR "
        "returned a failure `_safe` swallowed (#8135)"
    )
    assert STALE_PLAIN_DICT_CLAIM not in flat, (
        "the runbook still says a tool-level refusal returned as a plain dict "
        "reads `ok`. That class is closed (#9084): the tool bodies answer a "
        "refusal with an `_SafeError`, so the row is `exec_error`/`safe_error` "
        "like every other refusal"
    )
    assert CLOSED_REFUSAL_CLAIM in flat, (
        "the runbook must state that a tool-level refusal is recorded as a "
        "failure since #9084 — otherwise an operator reads `status == ok` as "
        "excluding only the `_safe` class"
    )
    assert GATE_SCOPE_CLAIM in flat, (
        "the runbook must say WHAT holds the class shut — a gate on the "
        "producers, not a `status` filter (#9084)"
    )
    assert GATE_MATCHED_SHAPE in flat, (
        "the runbook must scope the CLOSED claim to the shape the gate MATCHES "
        "(a dict carrying an `error` key, or an `_SafeError`): a refusal "
        "answered with a keyless plain dict is invisible to the gate and to a "
        "`status` filter alike (#9609 review)"
    )
    for residual, why in (
        (RESIDUAL_DOMAIN_ANSWER,
         "a payload may carry `error` because it is the ANSWER "
         "(`tortoise_get_operator` reports `is_operator: false`), and "
         "recording that as a failure would invent one (#4576)"),
        (RESIDUAL_NESTED_REFUSAL,
         "the seam reads the payload and its `result` wrap key only, so a "
         "payload nested under a section is not classified"),
    ):
        assert residual in flat, (
            "the runbook's CLOSED claim must NAME this residual, or an "
            f"operator reads `status == ok` as excluding it: {why}"
        )
    assert STALE_TOTAL_OUTAGE_NESTING not in flat, (
        "the runbook still says a refusal 'buried deeper than the seam reads' is "
        "the residual. Since #11153 a TOTAL orientation outage returns the refusal "
        "at the payload's top level and ships `isError: true`, so only a PARTIAL "
        "summary still nests — an operator filtering on `status` for orientation "
        "outages would be looking for rows that no longer read `ok`"
    )


def test_the_pin_reads_the_runbook_the_scorecard_names() -> None:
    """The pinned path is the file `activation_scorecard` LIMITATIONS cites.

    A silent rename (runbook moved or deleted) would otherwise turn the pin
    above into a `FileNotFoundError`-on-demand rather than a statement about a
    document nobody reads any more. Kept separate from the prose assertion so a
    missing file reports WHY it matters.
    """
    assert RUNBOOK.is_file(), (
        "docs/runbook/b7-activation-scorecard.md is gone; the B7 operator "
        "runbook is the live home of the `status == ok` semantics the "
        "activation scorecard measures (#8135)"
    )
