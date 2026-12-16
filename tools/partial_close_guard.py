#!/usr/bin/env python3
"""partial_close_guard — the INVERSE of the `Closes` verb (#13946, proposal 3).

The defect this closes
----------------------
Measured 2026-11-20: PR #13886 opened with

    Closes #13036 (row V2 only).

and GitHub closed the six-row capstone `#13036` **one second after the squash-merge**
(`bd020ff45b`, `closedAt 06:36:50Z`) with five rows never measured and the evidence document the
issue requires absent from `origin/main`. `#13036`'s own exit rule says a row that cannot be
measured is recorded as `UNMEASURED — <why>`, **never as a pass, and the issue stays open on it** —
so the merge did not merely under-deliver, it converted the remaining rows into work no tracker
points at. It was reopened **by hand**.

**GitHub's closing grammar has no notion of partial scope**: any `Closes`/`Fixes`/`Resolves #N`
fires on merge whatever qualifier surrounds it. So the only surface that can refuse the *effect* is
one that runs **after** the merge — and the one place a closing keyword is irreversible is the
issue's own state.

What this does, and why it is the shape that survives
----------------------------------------------------
`tools/issue_process_lint.py --arm pr-partial-close` (landed in #14771) is the READER: it compares
the rows a PR claims against the rows the ISSUE declares (its `## Satisfies` tick state, or its row
headings) and names the ones that would be closed unmeasured. It is mounted **warn-only** on
`closes-coherence.yml`, which is right for a PR surface — but a warning on a PR that has already
merged is read by nobody, and the close still fires. This module is the writer half of that pair:

1. on `issues: closed`, find the PRs GitHub recorded as closing the issue;
2. re-run the SAME reader on that PR body (no second grammar — this module imports
   `classify_partial_close`, `read_scope` and the `gh` seam from `issue_process_lint`; a second
   parser is how two surfaces start disagreeing about one predicate);
3. when the claim is partial, **REOPEN the issue and name the rows the merge closed unmeasured**,
   in one comment, with the instruction that would have prevented it.

⛔ IT IS NOT A GATE, AND IT CANNOT BE ONE. The rail merges with `PUT …/pulls/<n>/merge`; **GitHub**
closes the issue from the body's closing keyword — there is no close call for a lane to refuse
(`agent-infra/scripts/orchestrator-harness/chain-merge.sh` documents the same shape for the same
reason). A post-merge writer is the only mechanism that needs no new prose convention, no required
check, and no `issues: write` on a read-only PR workflow.

IT ONLY REOPENS A CLOSE A MERGE JUST CAUSED — MEASURED, NOT ASSUMED
--------------------------------------------------------------
`closedByPullRequestsReferences` is NOT "the PR that closed this issue": it is every PR GitHub
recorded as carrying a closing ref, and it goes STALE. Measured 2026-12-11 on the filing instance
itself — `#13036` carries **two** refs:

    #13886  merged 2026-11-20T06:36:49Z   (the partial close this issue was filed from)
    #15434  merged 2026-12-06T21:32:16Z   (the close that actually counts)
    issue   closedAt 2026-12-06T21:32:17Z — ONE second after #15434, sixteen DAYS after #13886

A guard that read the refs alone would reopen a legitimately-closed issue on the strength of a
stale ref, which is worse than not firing at all. So the closer is the PR whose `mergedAt` is at most
:data:`CLOSE_WINDOW_SECONDS` **before** the issue's `closedAt` — GitHub closes on merge synchronously
(the one-second gap above is the measured shape), and a merge AFTER the close cannot have caused it
(the ref list does carry those: `#15629` lists a PR merged 25 h later) — and a close with **no** such
PR is either a HUMAN close or a COMMIT-MESSAGE close (GitHub closes on a closing keyword in a commit
message without listing the PR as a linked PR, so the two are indistinguishable from these
artifacts), and is left alone, silently and by design.

IT REOPENS ONCE, AND NEVER FIGHTS A SECOND CLOSE
------------------------------------------------
An automatic reopen is only safe while it stays subordinate to a human decision. So:

* the reopen comment carries a machine-readable marker naming the PR and the rows it flagged;
* a re-delivery of the same `issues: closed` event (a re-run, a redelivered webhook) is a no-op for
  a different reason than the markers: the reopen already made the issue OPEN, so the run returns
  `not-closed` before it reads a single marker. The marker arms below are SECOND-CLOSE arms;
* a DIFFERENT claim closing the issue again means someone acted after reading the comment. The
  guard stands down with one note saying so. The suppression is **per close, not global**: a
  `stood-down` marker whose `pr=`/`claim=` match a repeat of the SAME close keeps the run silent,
  while a further DISTINCT partial close is noted once in turn — silence there would be a guard
  declining to say what it saw. A guard that reopens a second time is a guard arguing with a human.

⛔ **THE ONE-SHOT STATE LIVES IN A MARKER THE MOUNTED PATH MINTS, AND ONLY THAT PATH.** Markers are
author-scoped (:data:`MARKER_AUTHORS` — the account `github.token` posts as) because the marker string
is printed here and in the workflow header, so a comment QUOTING the guard would otherwise count as the
guard's own history and disable its only effect. The consequence, stated rather than implied: a
`--issue …` run from a workstation posts its comment as a HUMAN account, so **that** marker is never
recognised again — a first-aid run is one-shot only, and a later partial close will be reopened once
more before the guard stands down. The mounted workflow is the path with the guarantee; a local run is
a repair, not a state change the guard can see. (Carrying the state in a place that survives any
poster — a label or a hidden body marker — is a deliberate decision this file has not taken.)

Outcomes are counted and printed, one line each, because the interesting verdict here is usually
**not** "flagged": a closing PR on an issue that declares no rows is UNANSWERABLE (the arm cannot
compare what the issue never declared), and a silent close is indistinguishable from a complete one.
A green run must never be read as "every close was verified" — see `--json`'s `outcome` and the
counters on the human line.

Exit codes (the same vocabulary the reader uses)
------------------------------------------------
    0  nothing to do — not closed / closed-not-planned / no closing PR / claim complete /
       already handled by a previous run
    3  a partial close was found — REOPENED, or STOOD DOWN (a second close, noted and NOT reversed;
       or, under `--dry-run`, what would have happened)
    2  UNMEASURED — a `gh` read or write failed, or the closed issue's own rows could not be read,
       so no verdict was reached. NEVER a pass.

Usage
-----
    uv run python tools/partial_close_guard.py --issue 13036 --dry-run     # decide, write nothing
    uv run python tools/partial_close_guard.py --issue 13036               # act
    uv run python tools/partial_close_guard.py --issue 13036 --json        # one JSON document

`--dry-run` is the mode to reach for first: it prints the comment it WOULD post, so the wording is
reviewable without an issue being touched.
"""

from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level 3.11+-only import would
# fail first (D9 shape). Must be the FIRST statement after the docstring and `__future__`, and
# `tests/test_entry_point_python_guard.py` derives its corpus from `tools/*.py`, so a new tool
# without this guard reds a test in `main` the moment it is staged. The workflow invokes this tool as
# bare `python3` (#13946), which is exactly the case the guard exists for.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/partial_close_guard.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/partial_close_guard.py`"
    )

import argparse
import datetime
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

# The reader is the ONE grammar. `issue_process_lint` is imported as a module — not copied — so the
# arm that decides here is byte-identical to the arm CI mounts on every PR. Its own `_gh` is reused
# for the same reason: one subprocess seam, one timeout, one `Unmeasurable`.
_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))
import issue_process_lint as lint  # noqa: E402  (path setup above is deliberate)

RC_NOTHING = 0
RC_UNMEASURED = lint.RC_UNMEASURABLE      # 2
RC_PARTIAL = lint.RC_FINDINGS             # 3

#: The outcome tokens. One per decision the guard can reach, so a run always NAMES what it did —
#: the alternative (print nothing, exit 0) is the shape this repo has paid for repeatedly.
NOT_CLOSED = "not-closed"
NOT_PLANNED = "closed-not-planned"
NO_CLOSING_PR = "no-closing-pr"
ALREADY_HANDLED = "already-handled"
CLEAN = "claim-complete-or-unanswerable"
REOPENED = "reopened"
STAND_DOWN = "stood-down"

#: How long BEFORE the issue's `closedAt` a merge may be and still be the SAME event. GitHub closes
#: on merge synchronously — the measured gap on the filing instance is ONE second (`#15434` merged
#: 21:32:16Z, `#13036` closed 21:32:17Z) — so this is a generous bound for queueing latency, not a
#: tolerance to hide it in. Its job is to EXCLUDE a ref that merged days earlier (#13886, sixteen
#: days before the close), which is the false reopen this bound exists to prevent.
#:
#: ⛔ ONE-SIDED, AND THE DIRECTION IS THE POINT. A merge AFTER `closedAt` CANNOT have caused that
#: close, so it must never be selected — and the ref list really does carry such merges: measured on
#: #15629 (`closedAt 2026-12-09T12:45:13Z`, refs `[15633, 15752]`, where `#15752` merged
#: 2026-12-10T13:49:22Z, 25 h later). That gap is outside the window today, but `abs()` would admit
#: the same shape at five minutes — and would then REOPEN A HAND CLOSE, the false positive every
#: other arm of this module exists to make impossible.
CLOSE_WINDOW_SECONDS = 600

#: How close to the merge a close must be to be THAT merge's close rather than a later re-close. Used
#: only by the `already-handled` arm: inside this bound the issue's CLOSED state is the merge's own
#: doing (measured gap: one second), so re-evaluating it is a no-op. Beyond it, the same closer with
#: the same claim is a SECOND close and is stood down WITH its note — which is the documented
#: behaviour, and the difference a lookup keyed on the PR alone could not see.
SAME_CLOSE_SECONDS = 5

#: Markers live in the comment body, so the state the guard keys on is the issue's OWN artifact —
#: not a label, not a run record, not memory. `pr=` and `claim=` are BOTH REQUIRED: they are what
#: make the payload comparable, so a re-delivery is recognised as the SAME decision rather than a new
#: one, and a markless "<!-- partial-close-guard: reopened -->" is not a decision at all.
MARKER_REOPEN = "partial-close-guard: reopened"
MARKER_STANDDOWN = "partial-close-guard: stood-down"

#: ⛔ THE AUTHOR IS PART OF THE MARKER (review P2, #15887). Without it the guard's only effect is one
#: quoted line away from being disabled: this module's docstring and the workflow header both PRINT
#: the marker string, so a comment quoting the guard would count as the guard's own prior decision —
#: and a bare quote inserts itself as an empty claim, which takes every later close down the
#: stand-down arm. The marker counts only when the account that posts it is the one this tool runs as
#: in Actions (`github.token` ⇒ `github-actions[bot]`); anything else is prose about the guard.
#: The accounts a marker may be posted by, in **both spellings the two GitHub APIs use** — and that
#: is not cosmetic. `_issue_json` reads comments with `gh issue view --json comments`, which is the
#: GraphQL query, and there the Actions app's login is the slug **`github-actions`**; the REST
#: spelling is `github-actions[bot]` (measured on this repo: `issues/8040/comments` → REST
#: `github-actions[bot]`, `gh issue view 8040 --json comments` → `github-actions`). Listing only one
#: spelling made `read_markers` recognise NOTHING in production, so both marker arms were dead and a
#: second partial close was reopened again — unboundedly. Keep both; a future surface may use either.
MARKER_AUTHORS = frozenset({"github-actions[bot]", "github-actions"})

_MARKER_RE = re.compile(
    r"<!--\s*(?P<kind>partial-close-guard:\s*(?:reopened|stood-down))"
    r"\s+pr=(?P<pr>\d+)\s+claim=(?P<claim>[^\s>]+)\s*-->"
)


@dataclass
class Decision:
    """What the guard concluded, before anything is written.

    `detail` is the reader's own sentence (or the reason there was nothing to decide), so the human
    mode, the JSON mode and the annotation carry one description of one measurement.
    """

    issue: int
    outcome: str
    closing_prs: list[int] = field(default_factory=list)
    flagged_pr: int | None = None
    #: The closer's OWN repository, set ONLY when it differs from the target repo (a cross-repo
    #: `Closes OWNER/REPO#N`). `None` for the ordinary case, so every existing render stays `#N`; a
    #: foreign closer renders `owner/name#N`, because `#N` alone points at a DIFFERENT PR here. The
    #: API populates `repository` on EVERY ref, so this is a comparison against the target, never a
    #: presence test (review P2).
    flagged_repo: str | None = None
    #: True when `claimed`/`unclaimed` came from the issue's `## Satisfies` ticks rather than a PR's
    #: named rows, so the comment labels them as the issue's state (review P3, #15887).
    claimed_from_satisfies: bool = False
    claimed: list[str] = field(default_factory=list)
    unclaimed: list[str] = field(default_factory=list)
    detail: str = ""
    markers: dict[str, tuple[int | None, str]] = field(default_factory=dict)
    comment: str = ""

    @property
    def acted(self) -> bool:
        return self.outcome == REOPENED

    def as_dict(self) -> dict:
        return {"issue": self.issue, "outcome": self.outcome,
                "closing_prs": self.closing_prs, "flagged_pr": self.flagged_pr,
                "flagged_repo": self.flagged_repo,
                "claimed": self.claimed, "unclaimed": self.unclaimed,
                "markers": {k: {"pr": v[0], "claim": v[1]} for k, v in self.markers.items()},
                "detail": self.detail,
                "comment": self.comment or None}


@dataclass
class ClosingPR:
    """One PR GitHub recorded as closing the issue, with the one field that says WHETHER it did."""

    number: int
    body: str
    merged_at: datetime.datetime | None
    #: The ref's OWN repository (`owner/name`), when the API named one; `None` = read from the target.
    repo: str | None = None


# --- reads ----------------------------------------------------------------------------------
def _issue_json(issue: int, repo: str | None) -> dict:
    args = ["issue", "view", str(issue), "--json",
            "state,stateReason,closedAt,comments,closedByPullRequestsReferences,url"]
    if repo:
        args += ["--repo", repo]
    return json.loads(lint._gh(args))


def _parse_ts(raw: str | None) -> datetime.datetime | None:
    if not raw:
        return None
    try:
        return datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def read_closing_prs(refs: list[tuple[str | None, int]], repo: str | None) -> list[ClosingPR]:
    """Each closing ref's BODY and MERGE TIME — one `gh pr view` each, and only for that ref.

    The merge time is not decoration: it is the only datum that separates the PR that just closed the
    issue from a stale ref left by a PR that closed it weeks ago (see the module docstring's
    measurement). Reading the body in the same call keeps it one round trip per ref.
    """
    out: list[ClosingPR] = []
    for ref_repo, number in refs:
        args = ["pr", "view", str(number), "--json", "body,mergedAt"]
        # Each ref is read from ITS OWN repository: a cross-repo `Closes OWNER/REPO#N` is a real
        # closing channel, and resolving its number against the target repo reads a different PR.
        target = ref_repo or repo
        if target:
            args += ["--repo", target]
        data = json.loads(lint._gh(args))
        raw_merged = data.get("mergedAt")
        merged_at = _parse_ts(raw_merged)
        if raw_merged and merged_at is None:
            # ⛔ AN UNREADABLE `mergedAt` IS NOT "NEVER MERGED" (review P2, #15887). `_parse_ts`
            # returns `None` for TWO facts — this PR has no merge (a legitimate `null`) and the merge
            # time could not be parsed — and folding the second into the first makes `closers_of`
            # drop the ref, so the run reaches `no-closing-pr` and asserts "it was a HUMAN close".
            # Same class as the `closedAt` / `state` / `stateReason` refusals: abstain, never assume.
            raise lint.Unmeasurable(
                f"PR #{number} is a closing ref and its `mergedAt` is {raw_merged!r} — whether this "
                f"merge caused the close is UNKNOWN")
        out.append(ClosingPR(number=number, body=data.get("body") or "", merged_at=merged_at,
                             repo=ref_repo))
    return out


def closers_of(closed_at: datetime.datetime | None,
               prs: list[ClosingPR]) -> list[ClosingPR]:
    """The PRs that could have caused THIS close — `[]` when the close was not a merge.

    An empty result is a HUMAN close, or a COMMIT-MESSAGE close (GitHub closes on a closing keyword
    in a commit message without listing the PR as a linked PR), and is the correct reason to do
    nothing: a deliberate close is not a defect, and reopening one is the false positive this
    predicate exists to make impossible.

    `closed_at` is required to have been READ: `evaluate` raises `Unmeasurable` when a CLOSED issue's
    `closedAt` is missing or unparseable, because an unread timestamp cannot confirm that a merge
    caused the close — so the `None` branch below is unreachable from the caller and is kept only as
    a total-function fallback. It does NOT mean "a human close"; that is what a READABLE timestamp
    with no coinciding merge means.
    """
    if closed_at is None:
        return []
    window = datetime.timedelta(seconds=CLOSE_WINDOW_SECONDS)
    return [p for p in prs
            if p.merged_at is not None and datetime.timedelta(0) <= (closed_at - p.merged_at) <= window]


def read_markers(comments: list[dict]) -> dict[str, tuple[int | None, str]]:
    """The guard's own previous decisions, by kind — the LAST of each kind wins.

    TWO conditions, and both are load-bearing:

    * **author** — only :data:`MARKER_AUTHORS` counts. The marker is printed in this module's
      docstring and in the workflow header, so without this arm a comment QUOTING the guard would
      be read as the guard's own history (review P2, #15887).
    * **payload** — `pr=` and `claim=` are required by the pattern, so a bare marker is prose, not a
      decision. Read together with the author arm this is one rule: a marker counts when the account
      that mints markers minted THIS one, complete.

    Last-wins, not union: a re-posted marker has the newest statement of the guard's position, and
    reading every marker ever written would let an old `reopened` outlive a newer `stood-down`.
    """
    found: dict[str, tuple[int | None, str]] = {}
    for comment in comments:
        login = ((comment.get("author") or {}).get("login") or "").strip()
        if login not in MARKER_AUTHORS:
            continue
        for match in _MARKER_RE.finditer(comment.get("body") or ""):
            kind = re.sub(r"\s+", " ", match.group("kind")).strip()
            found[kind] = (int(match.group("pr")), match.group("claim"))
    return found


def _unclaimed_of(finding: lint.Finding) -> tuple[list[str], list[str]]:
    """`(claimed, unclaimed)` for the comment, from the reader's own evidence — never re-derived.

    Two sources, two vocabularies, and both are the ISSUE's: row ids (`V1`) from its row headings,
    criterion labels from its `## Satisfies` checklist. Re-parsing either here would be the second
    grammar this module exists to avoid.
    """
    ev = finding.evidence or {}
    if ev.get("source") == "satisfies":
        unclaimed = [lbl or "(unnamed criterion)" for lbl in ev.get("unticked_labels") or []]
        total = ev.get("total") or 0
        claimed = [f"{total - len(unclaimed)} of {total} ticked"] if total else []
        return claimed, unclaimed
    claimed = list(ev.get("claimed") or [])
    unclaimed = list(ev.get("unclaimed") or [])
    return claimed, unclaimed


def _pr_link(number: int | None, repo: str | None) -> str:
    """`#N`, or `owner/name#N` for a cross-repo closer — `#N` alone names a DIFFERENT PR here."""
    if not number:
        return "unknown"
    return f"{repo}#{number}" if repo else f"#{number}"


def _claim_key(unclaimed: list[str]) -> str:
    """A stable, marker-safe fingerprint of WHAT was flagged (rows or labels, order-independent)."""
    joined = ",".join(sorted(unclaimed))
    return re.sub(r"[^\w.,()\u00c0-\uffff+-]", "_", joined)[:180]


def compose_reopen_comment(decision: Decision) -> str:
    """The comment that turns a silent partial close into a tracked one.

    Written for the person who merges next, not for a log: what fired, which rows are unproven, what
    to write instead, and how to overrule the guard. The two field lists are the only prescription —
    everything else is the reason.
    """
    claimed = ", ".join(decision.claimed) or "nothing it stated"
    unclaimed = ", ".join(decision.unclaimed) or "(unnamed)"
    link = _pr_link(decision.flagged_pr, decision.flagged_repo)
    lines = [
        "⛔ **Reopened by `partial-close-guard` — a merge closed this issue claiming only some of "
        "its rows (#13946).**",
        "",
        f"PR {link} carried a closing keyword, and **GitHub fires it on merge whatever qualifier "
        f"surrounds it** — so the WHOLE issue closed, including the rows nothing measured.",
        "",
        # ⛔ the tick source's numbers are the ISSUE's `## Satisfies` state, not anything the PR
        # claimed — labelling them "claimed by the PR" asserted a claim the reader never made
        # (review P3, #15887).
        (f"* the issue's own tick state: **{claimed}**" if decision.claimed_from_satisfies
         else f"* claimed by the PR: **{claimed}**"),
        f"* closed UNMEASURED: **{unclaimed}**",
        "",
        "This issue's own exit rule is that a row which cannot be measured is recorded as "
        "`UNMEASURED — <why>` and the issue **stays open on it**, so it is reopened rather than "
        "left looking finished.",
        "",
        f"**To close it for real:** write `Satisfies #{decision.issue}: <the ids this PR proves>` + "
        f"`Refs #{decision.issue}` while rows remain, and keep the closing keyword "
        f"(`Closes #{decision.issue}`) for the PR that claims all of them — "
        "`docs/ops/ISSUE-WORKING-PROCESS.md` §7/§9.",
        "",
        "**If those rows ARE measured:** say so here and close the issue again. This guard reopens "
        "once and stands down on a second close — a human decision outranks it.",
        "",
        f"<!-- {MARKER_REOPEN} pr={decision.flagged_pr} "
        f"claim={_claim_key(decision.unclaimed)} -->",
    ]
    return "\n".join(lines)


def compose_standdown_comment(decision: Decision) -> str:
    """One note, once: the guard already spoke here and will not speak again.

    Stated rather than silent because the second close is the interesting event — it is the one that
    says a human read the reopen and disagreed, and a future reader of this issue should be able to
    see that the guard saw it too and deferred.
    """
    unclaimed = ", ".join(decision.unclaimed) or "(unnamed)"
    return "\n".join([
        "`partial-close-guard` re-raised the partial-close finding for this issue and is **standing "
        "down**: the issue was reopened once for it and has been closed again, so the close is "
        "treated as a deliberate decision.",
        "",
        f"Rows it flagged as unmeasured: **{unclaimed}** (from PR "
        f"{_pr_link(decision.flagged_pr, decision.flagged_repo)}).",
        "",
        "It will not reopen again. If those rows are still unproven, they need the issue reopened "
        "by hand — the guard no longer does it.",
        "",
        f"<!-- {MARKER_STANDDOWN} pr={decision.flagged_pr or 0} "
        f"claim={_claim_key(decision.unclaimed)} -->",
    ])


# --- the decision ---------------------------------------------------------------------------
def evaluate(issue: int, repo: str | None) -> Decision:
    """Decide what this closed issue needs — no writes, so it is safe to call from `--dry-run`.

    A `gh` failure raises `lint.Unmeasurable`; the caller turns that into rc 2. It is NOT caught
    here: an unreadable issue is not "nothing to do", and folding the two together is the false pass
    this whole file ranks worst.
    """
    data = _issue_json(issue, repo)
    state = str(data.get("state") or "").upper()
    if not state:
        # ⛔ AN UNREAD STATE IS UNMEASURED, NOT "NOT CLOSED" (review P2, #15887). The old fall-through
        # returned rc 0 GREEN while its own sentence said "in an unknown state" — the tool naming the
        # non-measurement and reporting the "nothing to do" verdict in the same breath.
        raise lint.Unmeasurable(
            f"issue #{issue}: `gh issue view` returned no `state` ({data.get('state')!r}) — whether "
            f"the issue is CLOSED is UNKNOWN, so nothing can be verified about the close")
    if state != "CLOSED":
        # Includes the ordinary re-run after a successful reopen: the issue is OPEN, so the event is
        # already satisfied. Never a second reopen, never a comment.
        return Decision(issue, NOT_CLOSED,
                        detail=f"issue #{issue} is {state or 'in an unknown state'}, not CLOSED")
    reason = str(data.get("stateReason") or "").upper()
    if not reason:
        # ⛔ AN UNREAD CLOSE REASON IS UNMEASURED (review P2, #15887). Reading a missing `stateReason`
        # as COMPLETED is the WRONG POLARITY: it cannot distinguish a deliberate `NOT_PLANNED` close
        # (duplicate / won't-fix / superseded) from a merge close, so the one arm that exists to keep
        # this guard off deliberate closes would be bypassed and the issue reopened.
        raise lint.Unmeasurable(
            f"issue #{issue} is CLOSED but `gh issue view` returned no `stateReason` "
            f"({data.get('stateReason')!r}) — a deliberate close cannot be told from a merge close, "
            f"so the close is UNMEASURED")
    if reason != "COMPLETED":
        # A `NOT_PLANNED` close is a decision already taken (duplicate / won't fix / superseded).
        # Reopening it would be bureaucracy pointed at a deliberate close.
        return Decision(issue, NOT_PLANNED,
                        detail=f"issue #{issue} was closed as {reason}, not COMPLETED")
    # ⛔ A CLOSING REF CARRIES ITS OWN REPOSITORY, AND A FOREIGN ONE IS A DIFFERENT PR (review P3,
    # #15887). GitHub documents cross-repo closing (`Closes OWNER/REPO#N` from a PR in ANOTHER repo),
    # and each ref is `{number, repository: {name, owner: {login}}}`. Keeping only the NUMBER read a
    # foreign ref as this repo's same-numbered PR — whose body/merge time then decided the close.
    # The tuple is `(owner/name or None, number)`; `None` means "the ref did not say", which is what
    # an older API shape would return and is read against the target repo as before.
    refs: list[tuple[str | None, int]] = []
    for r in (data.get("closedByPullRequestsReferences") or []):
        if not isinstance(r.get("number"), int):
            continue
        repository = r.get("repository") or {}
        owner = ((repository.get("owner") or {}).get("login") or "").strip()
        name = (repository.get("name") or "").strip()
        # ⛔ THE API ALWAYS NAMES THE REPOSITORY, INCLUDING FOR A SAME-REPO REF (measured on
        # #13036: both refs carry `daniel-ospina/tortoise`), so "is it foreign?" is a COMPARISON,
        # not a presence test. Storing the name unconditionally made every comment render
        # `owner/name#N` — the `#N` form the renderer promises became unreachable (review P2).
        ref_repo = f"{owner}/{name}" if owner and name else None
        if ref_repo and repo and ref_repo.lower() == repo.lower():
            ref_repo = None
        refs.append((ref_repo, r["number"]))
    refs.sort(key=lambda ref: (ref[0] or "", ref[1]))
    prs = [number for _repo, number in refs]
    if not prs:
        # ⛔ "NO LINKED PR" IS NOT "CLOSED BY HAND" (review P2, #15887). GitHub documents a THIRD
        # closing channel: a closing keyword in a COMMIT MESSAGE closes the issue on merge but does
        # NOT list the PR as a linked PR. So an empty ref list is also the state of a MERGE-CAUSED
        # close, and the run log may not assert "by hand" over it.
        return Decision(issue, NO_CLOSING_PR,
                        detail=(f"issue #{issue} has no linked pull request — it was closed by hand "
                                f"or by a closing keyword in a commit message, and neither is "
                                f"attributable from the artifacts this guard reads"))

    # The comment DICTS (not just their bodies): the marker arm is author-scoped, so the author is
    # part of the read (`read_markers`).
    comments = list(data.get("comments") or [])
    decision = Decision(issue, CLEAN, closing_prs=prs, markers=read_markers(comments))

    # ⛔ THE REFS ARE NOT THE CLOSER. `closedByPullRequestsReferences` keeps every PR that carried a
    # closing ref, and it goes stale: measured on the filing instance, `#13036` lists `#13886`
    # (merged 16 days earlier) beside `#15434` (merged one second before the close). Reading the refs
    # alone would reopen a correctly-closed issue on a stale ref, so the closer is restricted to the
    # merges that coincide with `closedAt` — and a close no merge coincides with is a HUMAN close,
    # which this guard never reverses.
    closed_at = _parse_ts(data.get("closedAt"))
    if closed_at is None:
        # ⛔ AN UNREADABLE `closedAt` IS UNMEASURED, NOT A HUMAN CLOSE (review P2, #15887). The whole
        # predicate below is "which merge coincides with the close"; without the timestamp it cannot
        # be answered at all. `closers_of`'s empty result means "a readable close that no merge
        # coincides with", and folding the unreadable case into it asserts a measurement the guard
        # never made — on the one path that can silently skip a real partial close.
        raise lint.Unmeasurable(
            f"issue #{issue} is CLOSED and names {len(prs)} closing ref(s), but its `closedAt` is "
            f"{data.get('closedAt')!r} — no merge can be attributed to the close, so whether the "
            f"claim was measured is UNKNOWN")
    closing = closers_of(closed_at, read_closing_prs(refs, repo))
    if not closing:
        return Decision(issue, NO_CLOSING_PR, closing_prs=prs, markers=decision.markers,
                        detail=(f"issue #{issue} was closed with no merge coinciding with its "
                                f"`closedAt` ({closed_at.isoformat()}) — a HUMAN close or a "
                                f"closing keyword in a commit message, neither attributable from "
                                f"these artifacts, so it is left alone ({len(prs)} closing ref(s) "
                                f"considered — none merged in the window before the close)"))

    # One `gh issue view` for the issue's own rows/criteria, via the reader's own composition.
    #
    # ⛔ A FAILED READ HERE IS UNMEASURED, NOT "NOTHING TO DO" (review P2, #15887). `read_scope`
    # CATCHES its own `Unmeasurable` and returns `{issue: None}` on purpose (one bad ref must not
    # abort a whole sweep); `classify_partial_close` then counts `unread` and produces NO finding. So
    # without this guard a rate-limited second read — the first read succeeded, the rows read did not
    # — fell into the `not flagged` arm below: rc 0, GREEN in the workflow, and a detail sentence
    # claiming a comparison against "the issue's own artifacts" that never happened. That is the one
    # shape this file exists to refuse. The reader already distinguishes `unread` from `abstained`;
    # this arm is what stops the distinction being discarded.
    scope_notes: list[str] = []
    scope = lint.read_scope([issue], repo, scope_notes)
    if not scope.get(issue):
        raise lint.Unmeasurable(
            "the closed issue's own rows/criteria could NOT be read, so the claim cannot be "
            "compared — " + ("; ".join(scope_notes) or "`read_scope` returned no scope"))
    # ⛔ THE WINDOW CAN HOLD MORE THAN ONE MERGE, AND ONLY THE NEAREST ONE IS THE CLOSER (review P1,
    # #15887). `prs` is sorted by ticket NUMBER, so taking the first in-window PR chose by number
    # rather than by time: with #100 merged 06:36 and #200 merged 06:40 closing the issue at 06:40:01,
    # the guard read #100 — the STALE one — named it in the comment, and reopened a close #200 had
    # completed; it also made a genuine SECOND close by #200 invisible (the marker named #100, so the
    # run returned `already-handled` and wrote nothing). GitHub closes on merge, so the LAST merge at
    # or before `closedAt` is the one that closed it, and an earlier in-window ref is stale in exactly
    # the way the days-old refs are.
    closer = max(closing, key=lambda p: p.merged_at)
    # ⛔ ONE ARM, NOT TWO. The reader's `unread` counter is the SAME condition this scope check reads
    # (`classify_partial_close` sets it from `scope_by_issue.get(issue) is None`), so a second guard
    # over it would be dead weight with no mutant that could redden it alone — the shape the review of
    # this very file has now flagged twice. `stats` is discarded deliberately.
    flagged, _stats = lint.classify_partial_close(closer.body, closer.number, scope, repo)
    if not flagged:
        # `clean`, `abstained` and `ambiguous` all land here ON PURPOSE: an issue that declares no
        # rows cannot be compared, and a silent partial close is indistinguishable from a complete
        # one — so flagging either would put bureaucracy on correct closes. The abstention is
        # counted by the reader; here the outcome says only that there is nothing to act on.
        # ⛔ "READ" WAS THE WRONG VERB (review P3, #15887): `closing` is the refs that MERGED inside
        # the window, while `read_closing_prs` read EVERY ref. On the filing instance the line said
        # "1 closing PR(s) read" beside a `--json` `closing_prs` of two. Name the window count.
        decision.detail = (f"issue #{issue}: {len(closing)} of {len(prs)} closing ref(s) merged "
                           f"inside the close window — the claim is complete or unanswerable from "
                           f"the issue's own artifacts; nothing to reopen")
        return decision

    # The finding carries the ISSUE it closes, never the PR, so the closer is kept beside it — the
    # alternative (re-walking the same body to recover the number) is a second pass over the same
    # measurement, and a place for the two to disagree.
    decision.flagged_pr, finding = closer.number, flagged[0]
    decision.flagged_repo = closer.repo
    claimed, unclaimed = _unclaimed_of(finding)
    decision.outcome = REOPENED
    decision.claimed = claimed
    decision.unclaimed = unclaimed
    decision.claimed_from_satisfies = (finding.evidence or {}).get("source") == "satisfies"
    decision.detail = finding.detail

    marker = decision.markers.get(MARKER_REOPEN)
    if marker is not None:
        # ⛔ SAME PR **AND** SAME CLAIM (review P2, #15887). Keying on the claim alone read a SECOND
        # partial close — a different PR that happens to leave the same rows unclaimed — as a re-run
        # of the first, returning `already-handled` silently where the module promises a stand-down
        # note. A redelivery cannot reach this arm at all (the reopen makes the issue OPEN, which
        # takes the early return), so marker-present ∧ CLOSED always means someone closed it again.
        # ⛔ THIS ARM IS DEFENSIVE, NOT A REDELIVERY PATH. A redelivery cannot reach it: `act()`
        # reopens before it comments, so a re-run sees `state == OPEN` and returns at the early
        # `not-closed` exit. Nor can the SAME PR close the issue twice — a merged PR closes once. So
        # `same` means "a marker names this exact close and the issue is CLOSED again", which no
        # production path produces; it is kept so a state we cannot imagine cannot double-write.
        # ⛔ AND ONLY WHEN THIS CLOSE COULD *BE* THE MERGE CLOSE (review P3, #15887). A hand or bot
        # `issue close` a few minutes after the merge, inside the window, re-triggers on the SAME
        # closer — and keying on `(pr, claim)` alone returned `already-handled` with NO note, the
        # opposite of the documented "stands down with one note". GitHub closes on merge
        # synchronously (the measured gap is one second), so an `already-handled` claim is only
        # credible when `closedAt` is that close; a later one is a second close → STAND_DOWN.
        merge_caused = (closed_at - closer.merged_at) <= datetime.timedelta(seconds=SAME_CLOSE_SECONDS)
        same = (merge_caused and marker[0] == decision.flagged_pr
                and marker[1] == _claim_key(unclaimed))
        if same:
            decision.outcome = ALREADY_HANDLED
            decision.detail = (f"issue #{issue}: this exact close (PR #{decision.flagged_pr}, "
                               f"unclaimed {_claim_key(unclaimed)}) was already raised by this "
                               f"guard — the same close does not reopen twice")
            return decision
        decision.outcome = STAND_DOWN
        decision.detail = (f"issue #{issue}: reopened once before (PR #{marker[0]}) and closed "
                           f"again by PR #{decision.flagged_pr} — standing down rather than "
                           f"reopening a second time")
        stood = decision.markers.get(MARKER_STANDDOWN)
        if stood is not None and stood == (decision.flagged_pr, _claim_key(unclaimed)):
            decision.outcome = ALREADY_HANDLED
            decision.detail = (f"issue #{issue}: already stood down for this exact close — no "
                               f"further note")
            return decision
        decision.comment = compose_standdown_comment(decision)
        return decision

    decision.comment = compose_reopen_comment(decision)
    return decision


# --- the writes -----------------------------------------------------------------------------
def act(decision: Decision, repo: str | None, wrote: list[str]) -> None:
    """Reopen (when that is the verdict), then explain. In that order, one call each.

    REOPEN FIRST is deliberate: the marker lives in the comment, and the comment is what makes a
    re-run idempotent. Posting it before a reopen that then failed would tell the next run "already
    handled" over an issue that is still closed — a fail-open this ordering cannot have. A failed
    comment after a successful reopen leaves the issue open with a red run (visible) rather than
    closed with a marker (invisible until someone reads a stale comment).

    `wrote` is the RECORD of what actually happened — appended after each call RETURNS — so the
    failure path can describe the world instead of asserting "nothing was written" over a reopen
    that succeeded. The reopen half is the one that changes the issue's state; the caller words its
    message from this list, never from the verdict.

    A STAND-DOWN writes the comment and NOT the reopen: the second close is deferred to, so the
    reopen half must be reachable only from `REOPENED` — the two outcomes share a writer, not a
    decision.
    """
    if decision.outcome == REOPENED:
        args = ["issue", "reopen", str(decision.issue)]
        if repo:
            args += ["--repo", repo]
        lint._gh(args)
        wrote.append("reopened")
    if decision.comment:
        args = ["issue", "comment", str(decision.issue), "--body", decision.comment]
        if repo:
            args += ["--repo", repo]
        lint._gh(args)
        wrote.append("commented")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Reopen a multi-row issue that a merge closed while claiming only some of its "
                    "rows (#13946). Reads with tools/issue_process_lint.py's own arm; writes the "
                    "inverse of the `Closes` verb, once, and never fights a second close.")
    ap.add_argument("--issue", type=int, required=True, help="the CLOSED issue to guard")
    ap.add_argument("--repo", default=None, help="owner/name (default: resolved from gh)")
    ap.add_argument("--dry-run", action="store_true",
                    help="decide and print, write nothing — the mode to review the wording with")
    # ⛔ `--json` AND `--annotate` ARE MUTUALLY EXCLUSIVE, NOT STACKABLE (review P3, #15887 round 5).
    # Both write to STDOUT, and the runner consumes `::notice` from stdout — so a caller that passed
    # both got "one JSON document" followed by an annotation, and `json.loads` on that stream fails
    # (`Extra data: line 23 column 1`). The notice cannot move to stderr without stopping being a
    # notice, so the pair is refused rather than resolved in silence: the same doctrine the reader
    # applies to its own `--json`/`--annotate`. Nothing in-tree passes both.
    out = ap.add_mutually_exclusive_group()
    out.add_argument("--json", action="store_true", help="emit one JSON document")
    out.add_argument("--annotate", action="store_true",
                     help="emit the GitHub Actions notice for a mutation (the workflow step's "
                          "surface) — the OUTCOME-SPECIFIC line lives here, so the notice cannot "
                          "describe a reopen on a stand-down. Refused together with --json: both "
                          "write stdout and only one of them is machine-parseable.")
    args = ap.parse_args(argv)

    wrote: list[str] = []
    try:
        repo = lint.resolve_repo(args.repo)
        decision = evaluate(args.issue, repo)
        # `acted` is the reopen; a STAND_DOWN writes its one note through the same writer but
        # reverses nothing. Either way the write is skipped entirely under `--dry-run`.
        if decision.comment and not args.dry_run:
            act(decision, repo, wrote)
    except lint.Unmeasurable as exc:
        # ⛔ "NOTHING WAS WRITTEN" IS A CLAIM ABOUT THE WORLD, SO IT IS READ FROM WHAT HAPPENED
        # (review P2, #15887). `act()` reopens BEFORE it comments, so a failed comment raises AFTER a
        # successful reopen: the old sentence told the operator the issue was untouched when it was
        # open, and the run log is the only place that says so.
        print(f"partial_close_guard: UNMEASURED — {exc}", file=sys.stderr)
        # ⛔ ONE ARM, AND IT IS THE REACHABLE ONE (review P3, #15887). `act()` is the last statement
        # in the `try`, and it appends "commented" only AFTER its `gh` call returns — so the only
        # state a raise can leave behind is `["reopened"]`. An `else` for "reopened AND commented"
        # was unreachable text, the same arm-with-no-mutant this file deleted for the rows read.
        done = ("the issue WAS REOPENED and the explanatory comment FAILED, so no marker is on it — "
                "a later run will not see this decision" if wrote == ["reopened"]
                else "nothing was written")
        print(f"::error title=partial-close-guard UNMEASURED::issue #{args.issue} — {exc}; {done}",
              file=sys.stderr)
        return RC_UNMEASURED

    would = (" (dry-run: nothing written)"
             if (args.dry_run and decision.outcome in (REOPENED, STAND_DOWN)) else "")
    if args.json:
        payload = decision.as_dict()
        payload["dry_run"] = bool(args.dry_run)
        print(json.dumps(payload, indent=2))
    else:
        print(f"partial_close_guard — issue #{decision.issue}: {decision.outcome}{would}")
        print(f"  {decision.detail}")
        if decision.comment and (decision.acted or decision.outcome == STAND_DOWN):
            print("  --- comment " + ("that WOULD be posted" if args.dry_run else "posted") + " ---")
            for line in decision.comment.splitlines():
                print(f"  {line}")

    if args.annotate:
        # ⛔ ONE SOURCE FOR THE OUTCOME WORDING (review P3, #15887). The workflow step used to print
        # `— reopened` for every rc 3, including a STAND_DOWN, which reverses nothing: a run log
        # asserting a mutation that did not happen. The tool knows the outcome; the caller does not.
        # ⛔ AND `--dry-run` IS A THIRD STATE (review P3, #15887 round 4): branching on the outcome
        # alone announced a REOPEN on a run that wrote nothing. `--annotate` is documented as the
        # workflow's surface, and a surface that can lie under a documented flag is the one place this
        # file may not. Four sentences, spelled out rather than assembled, and NO bare `else` — an
        # earlier cut ended with one and announced a stand-down on `already-handled` runs.
        if decision.outcome == REOPENED and args.dry_run:
            print(f"::notice title=partial-close-guard::issue #{decision.issue} WOULD be reopened — "
                  f"a merge closed it claiming only some of its rows, and the unclaimed rows would "
                  f"be named in the comment. Dry run: nothing was written.")
        elif decision.outcome == REOPENED:
            print(f"::notice title=partial-close-guard::issue #{decision.issue} was closed by a "
                  f"merge claiming only some of its rows — REOPENED, and the unclaimed rows are "
                  f"named in the comment")
        elif decision.outcome == STAND_DOWN and args.dry_run:
            print(f"::notice title=partial-close-guard::issue #{decision.issue} was closed again by "
                  f"a merge claiming only some of its rows — the guard WOULD stand down (an earlier "
                  f"reopen already covered a partial close here). Dry run: nothing was written.")
        elif decision.outcome == STAND_DOWN:
            print(f"::notice title=partial-close-guard::issue #{decision.issue} was closed again by "
                  f"a merge claiming only some of its rows — an earlier reopen already covered a "
                  f"partial close here, so the guard STOOD DOWN and reversed nothing")

    if decision.outcome not in (REOPENED, STAND_DOWN):
        return RC_NOTHING
    return RC_PARTIAL


if __name__ == "__main__":
    raise SystemExit(main())
