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
stale ref, which is worse than not firing at all. So the closer is the PR whose `mergedAt` is within
:data:`CLOSE_WINDOW_SECONDS` of the issue's `closedAt` — GitHub closes on merge synchronously (the
one-second gap above is the measured shape) — and a close with **no** such PR is a HUMAN close and
is left alone, silently and by design.

IT REOPENS ONCE, AND NEVER FIGHTS A SECOND CLOSE
------------------------------------------------
An automatic reopen is only safe while it stays subordinate to a human decision. So:

* the reopen comment carries a machine-readable marker naming the PR and the rows it flagged;
* a re-delivery of the same `issues: closed` event (a re-run, a redelivered webhook) finds its own
  marker and does **nothing** — the run is idempotent, not a second reopen;
* a DIFFERENT claim closing the issue again means someone acted after reading the comment. The
  guard stands down with one note saying so, and **that is the end of it** — a `stood-down` marker
  suppresses any further note. A guard that reopens a second time is a guard arguing with a human.

Outcomes are counted and printed, one line each, because the interesting verdict here is usually
**not** "flagged": a closing PR on an issue that declares no rows is UNANSWERABLE (the arm cannot
compare what the issue never declared), and a silent close is indistinguishable from a complete one.
A green run must never be read as "every close was verified" — see `--json`'s `outcome` and the
counters on the human line.

Exit codes (the same vocabulary the reader uses)
------------------------------------------------
    0  nothing to do — not closed / closed-not-planned / no closing PR / claim complete /
       already handled by a previous run
    3  a partial close was found — REOPENED (or WOULD_REOPEN under `--dry-run`)
    2  UNMEASURED — a `gh` read or write failed, so no verdict was reached. NEVER a pass.

Usage
-----
    uv run python tools/partial_close_guard.py --issue 13036 --dry-run     # decide, write nothing
    uv run python tools/partial_close_guard.py --issue 13036               # act
    uv run python tools/partial_close_guard.py --issue 13036 --json        # one JSON document

`--dry-run` is the mode to reach for first: it prints the comment it WOULD post, so the wording is
reviewable without an issue being touched.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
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

#: How far apart a merge and the issue's `closedAt` may be and still be the SAME event. GitHub closes
#: on merge synchronously — the measured gap on the filing instance is ONE second (`#15434` merged
#: 21:32:16Z, `#13036` closed 21:32:17Z) — so this is a generous bound for queueing and clock skew,
#: not a tolerance to hide latency in. Its job is to EXCLUDE a ref that merged days earlier (#13886,
#: sixteen days before the close), which is the false reopen this bound exists to prevent.
CLOSE_WINDOW_SECONDS = 600

#: Markers live in the comment body, so the state the guard keys on is the issue's OWN artifact —
#: not a label, not a run record, not memory. `pr=` and `claim=` make the payload comparable, which
#: is what lets an event re-delivery be recognised as the SAME decision instead of a new one.
MARKER_REOPEN = "partial-close-guard: reopened"
MARKER_STANDDOWN = "partial-close-guard: stood-down"
_MARKER_RE = re.compile(
    r"<!--\s*(?P<kind>partial-close-guard:\s*(?:reopened|stood-down))"
    r"(?:\s+pr=(?P<pr>\d+))?(?:\s+claim=(?P<claim>[^\s>]*))?\s*-->"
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


def read_closing_prs(numbers: list[int], repo: str | None) -> list[ClosingPR]:
    """Each closing ref's BODY and MERGE TIME — one `gh pr view` each, and only for that ref.

    The merge time is not decoration: it is the only datum that separates the PR that just closed the
    issue from a stale ref left by a PR that closed it weeks ago (see the module docstring's
    measurement). Reading the body in the same call keeps it one round trip per ref.
    """
    out: list[ClosingPR] = []
    for number in numbers:
        args = ["pr", "view", str(number), "--json", "body,mergedAt"]
        if repo:
            args += ["--repo", repo]
        data = json.loads(lint._gh(args))
        out.append(ClosingPR(number=number, body=data.get("body") or "",
                             merged_at=_parse_ts(data.get("mergedAt"))))
    return out


def closers_of(closed_at: datetime.datetime | None,
               prs: list[ClosingPR]) -> list[ClosingPR]:
    """The PRs that could have caused THIS close — `[]` when the close was not a merge.

    An empty result is a HUMAN close (or a commit with no PR) and is the correct reason to do
    nothing: a deliberate close is not a defect, and reopening one is the false positive this
    predicate exists to make impossible. `closed_at` missing is treated the same way rather than
    guessed at — an unreadable timestamp cannot confirm a merge caused the close.
    """
    if closed_at is None:
        return []
    window = datetime.timedelta(seconds=CLOSE_WINDOW_SECONDS)
    return [p for p in prs if p.merged_at is not None and abs(closed_at - p.merged_at) <= window]


def read_markers(comment_bodies: list[str]) -> dict[str, tuple[int | None, str]]:
    """The guard's own previous decisions, by kind — the LAST of each kind wins.

    Last-wins, not union: a lane that edits or re-posts has the newest statement of the guard's
    position, and reading every marker ever written would let an old `reopened` outlive a newer
    `stood-down`.
    """
    found: dict[str, tuple[int | None, str]] = {}
    for body in comment_bodies:
        for match in _MARKER_RE.finditer(body or ""):
            kind = re.sub(r"\s+", " ", match.group("kind")).strip()
            pr = int(match.group("pr")) if match.group("pr") else None
            found[kind] = (pr, match.group("claim") or "")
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
    link = f"#{decision.flagged_pr}"
    lines = [
        "⛔ **Reopened by `partial-close-guard` — a merge closed this issue claiming only some of "
        "its rows (#13946).**",
        "",
        f"PR {link} carried a closing keyword, and **GitHub fires it on merge whatever qualifier "
        f"surrounds it** — so the WHOLE issue closed, including the rows nothing measured.",
        "",
        f"* claimed by the PR: **{claimed}**",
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
        f"{'#' + str(decision.flagged_pr) if decision.flagged_pr else 'unknown'}).",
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
    if state != "CLOSED":
        # Includes the ordinary re-run after a successful reopen: the issue is OPEN, so the event is
        # already satisfied. Never a second reopen, never a comment.
        return Decision(issue, NOT_CLOSED,
                        detail=f"issue #{issue} is {state or 'in an unknown state'}, not CLOSED")
    reason = str(data.get("stateReason") or "").upper()
    if reason and reason != "COMPLETED":
        # A `NOT_PLANNED` close is a decision already taken (duplicate / won't fix / superseded).
        # Reopening it would be bureaucracy pointed at a deliberate close.
        return Decision(issue, NOT_PLANNED,
                        detail=f"issue #{issue} was closed as {reason}, not COMPLETED")
    prs = sorted({r.get("number") for r in (data.get("closedByPullRequestsReferences") or [])
                  if isinstance(r.get("number"), int)})
    if not prs:
        # Closed by hand (or by a commit with no PR): there is no claim to compare against.
        return Decision(issue, NO_CLOSING_PR,
                        detail=f"issue #{issue} has no closing PR reference — closed by hand")

    comments = [(c.get("body") or "") for c in (data.get("comments") or [])]
    decision = Decision(issue, CLEAN, closing_prs=prs, markers=read_markers(comments))

    # ⛔ THE REFS ARE NOT THE CLOSER. `closedByPullRequestsReferences` keeps every PR that carried a
    # closing ref, and it goes stale: measured on the filing instance, `#13036` lists `#13886`
    # (merged 16 days earlier) beside `#15434` (merged one second before the close). Reading the refs
    # alone would reopen a correctly-closed issue on a stale ref, so the closer is restricted to the
    # merges that coincide with `closedAt` — and a close no merge coincides with is a HUMAN close,
    # which this guard never reverses.
    closing = closers_of(_parse_ts(data.get("closedAt")), read_closing_prs(prs, repo))
    if not closing:
        return Decision(issue, NO_CLOSING_PR, closing_prs=prs, markers=decision.markers,
                        detail=(f"issue #{issue} was closed with no merge coinciding with its "
                                f"`closedAt` ({data.get('closedAt') or 'unreadable'}), so it was "
                                f"a HUMAN close and is left alone (the {len(prs)} closing "
                                f"ref(s) are older merges)"))

    # One `gh issue view` for the issue's own rows/criteria, via the reader's own composition.
    scope = lint.read_scope([issue], repo)
    flagged: list[tuple[int, lint.Finding]] = []
    for pr in closing:
        found, _stats = lint.classify_partial_close(pr.body, pr.number, scope, repo)
        flagged.extend((pr.number, f) for f in found)
    if not flagged:
        # `clean`, `abstained` and `ambiguous` all land here ON PURPOSE: an issue that declares no
        # rows cannot be compared, and a silent partial close is indistinguishable from a complete
        # one — so flagging either would put bureaucracy on correct closes. The abstention is
        # counted by the reader; here the outcome says only that there is nothing to act on.
        decision.detail = (f"issue #{issue}: {len(closing)} closing PR(s) read — the claim is "
                           f"complete or unanswerable from the issue's own artifacts; nothing to "
                           f"reopen")
        return decision

    # The finding carries the ISSUE it closes, never the PR, so the PR is kept beside it in the
    # loop above — the alternative (re-walking the same bodies to recover the number) is a second
    # pass over the same measurement, and a place for the two to disagree.
    decision.flagged_pr, finding = flagged[0]
    claimed, unclaimed = _unclaimed_of(finding)
    decision.outcome = REOPENED
    decision.claimed = claimed
    decision.unclaimed = unclaimed
    decision.detail = finding.detail

    marker = decision.markers.get(MARKER_REOPEN)
    if marker is not None:
        same = marker[1] == _claim_key(unclaimed)
        if same:
            decision.outcome = ALREADY_HANDLED
            decision.detail = (f"issue #{issue}: this exact claim (PR #{decision.flagged_pr}, "
                               f"unclaimed {_claim_key(unclaimed)}) was already raised by this "
                               f"guard — a re-run of the same close does not reopen twice")
            return decision
        decision.outcome = STAND_DOWN
        decision.detail = (f"issue #{issue}: reopened once before for PR #{marker[0] or '?'} and "
                           f"closed again — standing down rather than reopening a second time")
        stood = decision.markers.get(MARKER_STANDDOWN)
        if stood is not None and stood[1] == _claim_key(unclaimed):
            decision.outcome = ALREADY_HANDLED
            decision.detail = (f"issue #{issue}: already stood down for this claim — no further "
                               f"note")
            return decision
        decision.comment = compose_standdown_comment(decision)
        return decision

    decision.comment = compose_reopen_comment(decision)
    return decision


# --- the writes -----------------------------------------------------------------------------
def act(decision: Decision, repo: str | None) -> None:
    """Reopen (when that is the verdict), then explain. In that order, one call each.

    REOPEN FIRST is deliberate: the marker lives in the comment, and the comment is what makes a
    re-run idempotent. Posting it before a reopen that then failed would tell the next run "already
    handled" over an issue that is still closed — a fail-open this ordering cannot have. A failed
    comment after a successful reopen leaves the issue open with a red run (visible) rather than
    closed with a marker (invisible until someone reads a stale comment).

    A STAND-DOWN writes the comment and NOT the reopen: the second close is deferred to, so the
    reopen half must be reachable only from `REOPENED` — the two outcomes share a writer, not a
    decision.
    """
    if decision.outcome == REOPENED:
        args = ["issue", "reopen", str(decision.issue)]
        if repo:
            args += ["--repo", repo]
        lint._gh(args)
    if decision.comment:
        args = ["issue", "comment", str(decision.issue), "--body", decision.comment]
        if repo:
            args += ["--repo", repo]
        lint._gh(args)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Reopen a multi-row issue that a merge closed while claiming only some of its "
                    "rows (#13946). Reads with tools/issue_process_lint.py's own arm; writes the "
                    "inverse of the `Closes` verb, once, and never fights a second close.")
    ap.add_argument("--issue", type=int, required=True, help="the CLOSED issue to guard")
    ap.add_argument("--repo", default=None, help="owner/name (default: resolved from gh)")
    ap.add_argument("--dry-run", action="store_true",
                    help="decide and print, write nothing — the mode to review the wording with")
    ap.add_argument("--json", action="store_true", help="emit one JSON document")
    args = ap.parse_args(argv)

    try:
        repo = lint.resolve_repo(args.repo)
        decision = evaluate(args.issue, repo)
        # `acted` is the reopen; a STAND_DOWN writes its one note through the same writer but
        # reverses nothing. Either way the write is skipped entirely under `--dry-run`.
        if decision.comment and not args.dry_run:
            act(decision, repo)
    except lint.Unmeasurable as exc:
        print(f"partial_close_guard: UNMEASURED — {exc}", file=sys.stderr)
        print(f"::error title=partial-close-guard UNMEASURED::issue #{args.issue} — {exc}; the "
              f"issue's state was NOT verified and nothing was written", file=sys.stderr)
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

    if decision.outcome not in (REOPENED, STAND_DOWN):
        return RC_NOTHING
    return RC_PARTIAL


if __name__ == "__main__":
    raise SystemExit(main())
