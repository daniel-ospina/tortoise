"""Tests for tools/partial_close_guard.py — the writer half of #13946.

WHAT THIS FILE IS FOR
---------------------
`tools/issue_process_lint.py --arm pr-partial-close` (the READER, #14771) is already covered by
`tests/test_issue_process_lint.py`; this file does not re-test the grammar. It tests the four things
the WRITER can get wrong, each of which is a distinct failure mode:

    a partial close a merge JUST caused   -> REOPENED, naming the unclaimed rows
    the same issue, closed by HAND later  -> nothing. A stale closing ref is not a closer.
    a close that is already complete      -> nothing. No bureaucracy on a correct close.
    a re-run / a second close             -> idempotent, then stands down. Never a second reopen.

The re-run and second-close cases are the ones an automatic re opener gets wrong in production: an
event can be redelivered, and a guard that reopens twice is arguing with a human.

NOTHING HERE TOUCHES THE NETWORK: the `gh` seam (`issue_process_lint._gh`) is replaced by a fake that
serves the artifacts and RECORDS every call, so "did it write?" is asserted from the calls made
rather than from a return code — the mistake that let a write-less guard read as working.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import partial_close_guard as G  # noqa: E402

#: The six row headings of the filing instance, in the shape #13036 declares them
#: (`### V1 · …`). One line each: the reader only needs the heading, and a faithful heading is what
#: makes `row_ids` see six rows rather than none.
CAPSTONE_BODY = "\n".join([
    "## Capstone verification",
    "",
    "## The bar — all six must be measured, not asserted",
    "",
    "### V1 · The targets are met, read from the artifacts that own them",
    "### V2 · Every one of the 27 tools actually answers — called, not listed",
    "### V3 · The retired names still answer — no client broke",
    "### V4 · No capability was silently dropped",
    "### V5 · The ontology holds",
    "### V6 · Docs and the declaration cannot drift from the code",
])

#: PR #13886's body VERBATIM (128 lines, `gh pr view 13886 --json body`). The whole body, not its
#: first line: this arm scans past the keyword, and the real body carries the `| V1 |`…`| V6 |` table
#: that would trip a mention-vs-claim regression the first line alone cannot see.
PARTIAL_PR_BODY = (Path(__file__).parent / "fixtures"
                   / "issue-13946-pr-13886-body.txt").read_text()

#: The two merge timestamps MEASURED on #13036 (2026-12-11): #13886 merged 2026-11-20T06:36:49Z and
#: #15434 merged 2026-12-06T21:32:16Z, one second before the close that counts. The guard's whole
#: stale-ref predicate is graded against these two numbers rather than against an invented gap.
PARTIAL_MERGE = "2026-11-20T06:36:49Z"
PARTIAL_CLOSE = "2026-11-20T06:36:50Z"
LATER_MERGE = "2026-12-06T21:32:16Z"
LATER_CLOSE = "2026-12-06T21:32:17Z"


#: The login `GH_TOKEN: ${{ github.token }}` resolves to, **as `gh issue view --json comments`
#: returns it**. That query is GraphQL, and there the Actions app's login is the slug
#: `github-actions`; the REST spelling `github-actions[bot]` is a DIFFERENT string (measured on this
#: repo: `issues/8040/comments` → `github-actions[bot]`, `gh issue view 8040 --json comments` →
#: `github-actions`). The fixture must use the spelling the tool READS, or it can only ever confirm
#: the spelling the tool wishes it read — which is how the author arm was dead in production while
#: every marker test passed.
MARKER_LOGIN = "github-actions"
#: The REST spelling, exercised separately so the two surfaces can never silently diverge again.
MARKER_LOGIN_REST = "github-actions[bot]"


def _ref_dict(ref):
    """One `closedByPullRequestsReferences` entry, in the shape `gh issue view` returns.

    A bare int means "a PR in the target repo" — the ordinary case. A `(number, "owner/name")` tuple
    reproduces GitHub's cross-repo closing (`Closes OWNER/REPO#N`), which is a real channel and the
    only way to witness that the ref is read from ITS OWN repository.
    """
    if isinstance(ref, tuple):
        number, full = ref
        owner, name = full.split("/", 1)
        return {"number": number,
                "repository": {"name": name, "owner": {"login": owner}}}
    # A bare int is the TARGET repo — and the API still populates `repository` for it (measured on
    # #13036: both same-repo refs carry `daniel-ospina/tortoise`). Emitting a bare `{"number": n}`
    # here would be a shape the API never returns, and would hide the normalisation that keeps the
    # comment rendering `#N` for a same-repo closer (review P2, #15887).
    return {"number": ref,
            "repository": {"name": "tortoise", "owner": {"login": "daniel-ospina"}}}


class FakeGh:
    """The `gh` seam: serves the artifacts, records every call, writes nothing.

    Keyed exactly like `gh`'s own command line so a test reads as the invocation it fakes, and every
    mutation lands in `calls` — the only honest way to assert "it reopened" and "it did not reopen".
    """

    def __init__(self, *, state="CLOSED", state_reason="COMPLETED", closed_at=PARTIAL_CLOSE,
                 comments=(), refs=(), issue_body=CAPSTONE_BODY,
                 prs=None, body_for_issues=None, author=MARKER_LOGIN):
        self.state = state
        self.state_reason = state_reason
        self.closed_at = closed_at
        # `comments` are (author, body) pairs, or bare bodies authored by the guard itself — the
        # author is load-bearing now (`MARKER_AUTHORS`), so the fixture carries it.
        self.comments = [(c if isinstance(c, tuple) else (author, c)) for c in comments]
        self.refs = list(refs)
        self.issue_body = issue_body if body_for_issues is None else body_for_issues
        # `number -> {"body": …, "mergedAt": …}` — the two fields the guard decides on.
        self.prs = prs or {}
        self.calls: list[list[str]] = []

    def __call__(self, args, timeout=60):
        args = list(args)
        self.calls.append(args)
        if args[:2] == ["issue", "view"]:
            fields = args[args.index("--json") + 1]
            if fields == "body,comments":
                return json.dumps({"body": self.issue_body, "comments": self._comment_dicts()})
            return json.dumps({"state": self.state, "stateReason": self.state_reason,
                               "closedAt": self.closed_at,
                               "comments": self._comment_dicts(),
                               "closedByPullRequestsReferences":
                                   [_ref_dict(r) for r in self.refs],
                               "url": "https://example.invalid/issue"})
        if args[:2] == ["pr", "view"]:
            number = int(args[2])
            return json.dumps(self.prs[number])
        if args[:2] == ["issue", "reopen"]:
            self.state = "OPEN"
            return "{}"
        if args[:2] == ["issue", "comment"]:
            # The account `github.token` resolves to — the only one whose marker counts.
            self.comments.append((MARKER_LOGIN, args[args.index("--body") + 1]))
            return ""
        raise AssertionError(f"unexpected gh invocation: {args}")

    def _comment_dicts(self) -> list[dict]:
        return [{"author": {"login": login}, "body": body} for login, body in self.comments]

    @property
    def writes(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] in (["issue", "reopen"], ["issue", "comment"])]


@pytest.fixture()
def seam(monkeypatch):
    """Install a `FakeGh` and hand it back, without leaking the patch to other tests."""
    def install(**kwargs) -> FakeGh:
        fake = FakeGh(**kwargs)
        monkeypatch.setattr(G.lint, "_gh", fake)
        return fake
    return install


def _pr(body, merged_at):
    return {"body": body, "mergedAt": merged_at}


def _run(issue=13036, repo="daniel-ospina/tortoise", **kwargs):
    return G.main(["--issue", str(issue), "--repo", repo, *kwargs.pop("argv", ())])


# --- the instance the issue was filed from --------------------------------------------------
def test_the_filing_instance_reopens_and_names_the_five_unmeasured_rows(seam):
    """#13886 at #13886's own merge time: reopened, and the comment names V1,V3,V4,V5,V6.

    This is the whole deliverable in one case, driven by the real artifacts and the real timestamps.
    It is a write test, not a verdict test: the assertion the defect needs is that the issue's STATE
    was changed and the reason is on it, because a silent reopen is as untracked as a silent close.
    """
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    assert _run() == G.RC_PARTIAL

    assert [c[:3] for c in fake.writes] == [["issue", "reopen", "13036"],
                                            ["issue", "comment", "13036"]], fake.writes
    posted = fake.comments[-1][1]
    assert "V1, V3, V4, V5, V6" in posted
    # the ORDINARY case must render `#N`: the API names the repository on every ref, so a presence
    # test would print `daniel-ospina/tortoise#13886` on every comment this guard ever posts.
    assert "PR #13886 carried a closing keyword" in posted, posted[:400]
    assert "daniel-ospina/tortoise#13886" not in posted
    assert "Closes #13036" in posted and "Satisfies #13036" in posted
    assert f"<!-- {G.MARKER_REOPEN} pr=13886 claim=V1,V3,V4,V5,V6 -->" in posted


#: #15434's body VERBATIM (131 lines), captured with `gh pr view 15434 --json body` at #15887's
#: head. Kept whole rather than excerpted: this arm reads the WHOLE body — the closing keyword, then
#: the affirmative-all scan and the proper-subset clause check over the rest — and the real body
#: names `V2` on four lines (five occurrences), which is exactly what a "closing tail" excerpt would
#: have hidden. An
#: earlier excerpt was reported as a false evidence record for that reason (review P2, #15887).
#: `.txt`, not `.md`: this is a CAPTURED ARTIFACT, not documentation — and `tools/docs_lint_baseline`
#: takes its population from `git ls-files '*.md'`, so a `.md` here would enter the `docs` check and
#: make a PR body's prose a lint target of this repo.
LATER_PR_BODY = (Path(__file__).parent / "fixtures"
                 / "issue-13946-pr-15434-body.txt").read_text()


def test_a_cross_repo_closing_ref_is_read_from_its_own_repository(seam):
    """GitHub closes cross-repo (`Closes OWNER/REPO#N`), and the ref carries its repository.

    Keeping only the NUMBER resolved a foreign ref against the target repo, i.e. a DIFFERENT PR whose
    body and merge time then decided the close. Each ref must be read from the repository it names.
    """
    fake = seam(refs=[(77, "someone/elsewhere")],
                prs={77: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    assert _run() == G.RC_PARTIAL
    reads = [c for c in fake.calls if c[:2] == ["pr", "view"]]
    assert reads, fake.calls
    assert "--repo" in reads[0] and reads[0][reads[0].index("--repo") + 1] == "someone/elsewhere", reads
    # and the ATTRIBUTION a human reads says which repository, or `#77` names a different PR here
    posted = fake.comments[-1][1]
    assert "someone/elsewhere#77" in posted, posted
    assert "<!-- partial-close-guard: reopened pr=77" in posted


def test_a_stale_closing_ref_is_not_the_closer(seam):
    """MEASURED HAZARD (#13036 today): two closing refs, sixteen days apart. Only the recent one counts.

    `closedByPullRequestsReferences` keeps every PR that ever carried a closing ref. On the LIVE
    artifact the issue was closed 2026-12-06 — by #15434, one second after its merge — while #13886,
    the partial-claim PR, merged sixteen days earlier. A guard that read the ref list as "the closer"
    would reopen a correctly-closed issue on a stale ref, which is worse than not firing at all.

    Fidelity, stated exactly: BOTH bodies are the real artifacts, verbatim, in `tests/fixtures/`
    (#13886: 128 lines; #15434: 131), and both merge times ARE the measured ones. Not excerpts:
    this arm scans the whole body past the closing keyword.
    """
    fake = seam(refs=[13886, 15434],
                prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE),
                     15434: _pr(LATER_PR_BODY, LATER_MERGE)},
                closed_at=LATER_CLOSE)
    assert _run() == G.RC_NOTHING
    assert fake.writes == [], "a stale ref must not close-guard a legitimate close"


def test_a_hand_close_is_left_alone(seam):
    """The ordinary case: a human closes the issue. No merge coincides with `closedAt`, so nothing.

    Without this arm the guard would reverse a deliberate close whenever the issue had EVER been
    named by a closing keyword — the false positive that would make it unbearable on a real tracker.
    """
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)},
                closed_at="2026-12-01T09:00:00Z")   # eleven days after the merge: a human close
    assert _run() == G.RC_NOTHING
    assert fake.writes == []


@pytest.mark.parametrize("closed_at", [None, "", "not-a-timestamp"])
def test_an_unreadable_close_time_is_unmeasured_not_a_human_close(seam, capsys, closed_at):
    """A CLOSED issue with closing refs but no READABLE `closedAt` cannot be attributed to a merge.

    `no-closing-pr` means "a readable close that no merge coincides with" — a genuine human close,
    and the arm that keeps this guard off deliberate closures. Folding the unreadable case into it
    reports a verdict the guard did not reach, on the one path that can silently skip a real partial
    close. So it is rc 2, nothing written, and the job red.
    """
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)},
                closed_at=closed_at)
    assert _run() == G.RC_UNMEASURED
    assert fake.writes == []
    assert "UNMEASURED" in capsys.readouterr().err


def test_a_merge_AFTER_the_close_is_not_the_closer(seam):
    """The window is ONE-SIDED: a merge that happened after `closedAt` cannot have caused it.

    The measured hazard is real, not hypothetical — `#15629` (`closedAt 2026-12-09T12:45:13Z`) lists
    `#15752`, merged 2026-12-10T13:49:22Z, 25 h LATER. That gap is outside any window, but the same
    shape at five minutes would, under a symmetric `abs()` comparison, be selected as the closer and
    REOPEN A HAND CLOSE — the false positive every other arm of this guard exists to make impossible.
    """
    fake = seam(refs=[15999], prs={15999: _pr(PARTIAL_PR_BODY, "2026-11-20T06:41:50Z")},
                closed_at=PARTIAL_CLOSE)   # the merge is 5 min AFTER the close: not the closer
    assert _run() == G.RC_NOTHING
    assert fake.writes == []


@pytest.mark.parametrize("kwargs", [{"state": ""}, {"state_reason": ""}])
def test_an_unread_state_or_reason_is_unmeasured(seam, capsys, kwargs):
    """An unread `state`/`stateReason` is a non-measurement, never a verdict.

    `state` absent used to fall through to `not-closed` — rc 0 GREEN while the sentence itself said
    "in an unknown state". `stateReason` absent used to be read as COMPLETED, the WRONG POLARITY:
    a deliberate `NOT_PLANNED` close (duplicate / won't-fix) became indistinguishable from a merge
    close, bypassing the one arm that keeps this guard off deliberate closes.
    """
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)}, **kwargs)
    assert _run() == G.RC_UNMEASURED
    assert fake.writes == []
    assert "UNMEASURED" in capsys.readouterr().err


def test_an_unreadable_merge_time_is_unmeasured_not_a_human_close(seam, capsys):
    """`mergedAt` present but unparseable is NOT "never merged" — it is a non-measurement.

    `_parse_ts` returns `None` for two different facts: this PR has no merge (a legitimate `null` from
    `gh`) and the merge time could not be parsed. Folding the second into the first drops the ref, so
    the run reaches `no-closing-pr` and asserts "it was a HUMAN close" — the same class of fail-open
    the `closedAt` / `state` / `stateReason` refusals closed.
    """
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, "not-a-timestamp")})
    assert _run() == G.RC_UNMEASURED
    assert fake.writes == []
    assert "UNMEASURED" in capsys.readouterr().err


def test_the_NEAREST_in_window_merge_is_the_closer_not_the_lowest_ticket(seam):
    """Two refs inside the window: the LAST merge before `closedAt` closed the issue, not the first.

    `prs` is sorted by ticket NUMBER, and the window admits any merge within ten minutes, so taking
    the first in-window ref chose by number rather than by time. With #100 (partial, merged 06:36) and
    #200 (complete, merged 06:40) closing at 06:40:01, that read the STALE #100 and reopened a close
    #200 had completed — the stale-ref defect the window exists to prevent, resurfacing inside it.
    """
    fake = seam(refs=[100, 200],
                prs={100: _pr(PARTIAL_PR_BODY, "2026-11-20T06:36:00Z"),
                     200: _pr("Closes #13036\n\nAll six rows measured.\n",
                              "2026-11-20T06:40:00Z")},
                closed_at="2026-11-20T06:40:01Z")
    assert _run() == G.RC_NOTHING
    assert fake.writes == [], "the nearer, COMPLETE close must not be reopened on the older ref"


def test_a_second_close_inside_the_window_is_not_a_re_run(seam):
    """A second close by the NEARER merge stands down — it must not read as `already-handled`.

    Selecting the closer by ticket number made a genuine second close invisible: the marker named the
    older PR, `(pr, claim)` matched it, and the run returned `already-handled` with no reopen and no
    note, leaving the issue closed and unmeasured.
    """
    marker = f"<!-- {G.MARKER_REOPEN} pr=100 claim=V1,V3,V4,V5,V6 -->"
    fake = seam(refs=[100, 200],
                prs={100: _pr(PARTIAL_PR_BODY, "2026-11-20T06:36:00Z"),
                     200: _pr(PARTIAL_PR_BODY, "2026-11-20T06:40:00Z")},
                closed_at="2026-11-20T06:40:01Z", comments=[marker])
    assert _run() == G.RC_PARTIAL
    assert [c[:2] for c in fake.writes] == [["issue", "comment"]], (
        "a second close is deferred to with a note, and never reopened twice")
    assert f"<!-- {G.MARKER_STANDDOWN} pr=200" in fake.comments[-1][1]


def test_an_issue_with_no_linked_pr_is_left_alone_and_names_both_channels(seam, capsys):
    """The EMPTY-ref arm — the commit-message residual this PR declares — had no witness.

    `prs == []` is the only path that produces "no linked pull request — closed by hand or by a
    closing keyword in a commit message". GitHub closes on a commit-message keyword WITHOUT linking
    the PR, so the two channels are indistinguishable from these artifacts; the sentence must name
    both rather than assert "by hand". `test_a_hand_close_is_left_alone` exercises the OTHER
    `no-closing-pr` arm (a stale ref with no merge inside the window), so folding the two arms back
    together would have reddened nothing.
    """
    fake = seam(refs=[], prs={})
    assert _run() == G.RC_NOTHING
    assert fake.writes == []
    out = capsys.readouterr().out
    assert "no linked pull request" in out, out
    assert "closed by hand" in out and "commit message" in out, out


SATISFIES_ISSUE_BODY = """Capstone.

## Satisfies
- [x] V1 · the targets are met
- [ ] V2 · every tool answers
- [ ] V3 · no capability dropped
"""


def test_a_satisfies_checklist_is_flagged_and_labelled_as_the_issues_state(seam):
    """The `satisfies` SOURCE had no witness: every other case uses row HEADINGS.

    This branch produces the marker's `claim=` payload — the key the one-reopen cap compares — and the
    comment's row list, so breaking it reddened nothing. It also labelled an `## Satisfies` count
    "claimed by the PR", when the numbers are the ISSUE's tick state and no PR-side claim exists
    (review P3, #15887).
    """
    fake = seam(refs=[13886], prs={13886: _pr("Closes #13036\n", PARTIAL_MERGE)},
                issue_body=SATISFIES_ISSUE_BODY)
    assert _run() == G.RC_PARTIAL
    assert [c[:2] for c in fake.writes] == [["issue", "reopen"], ["issue", "comment"]]
    posted = fake.comments[-1][1]
    assert "V2 · every tool answers" in posted and "V3 · no capability dropped" in posted
    assert "claimed by the PR" not in posted, posted
    assert "the issue's own tick state" in posted, posted
    # the marker's payload is the SANITISED claim key the one-reopen cap compares
    assert f"<!-- {G.MARKER_REOPEN} pr=13886 claim=V2___every_tool_answers,V3___no_capability_dropped" in posted


def test_a_reclose_inside_the_window_stands_down_with_its_note(seam):
    """A SECOND close by the SAME merge, minutes later, is not the merge's close.

    GitHub closes on merge synchronously (measured gap: one second). A hand or bot `issue close`
    inside `CLOSE_WINDOW_SECONDS` re-triggers on the same closer and the same claim, so a lookup
    keyed on `(pr, claim)` alone returned `already-handled` and wrote NOTHING — the opposite of the
    documented "stands down with one note". It now stands down, with the note.
    """
    marker = f"<!-- {G.MARKER_REOPEN} pr=13886 claim=V1,V3,V4,V5,V6 -->"
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)},
                comments=[marker], closed_at="2026-11-20T06:41:00Z")   # 251 s after the merge
    assert _run() == G.RC_PARTIAL
    assert [c[:2] for c in fake.writes] == [["issue", "comment"]], "deferred to, never reopened twice"
    assert f"<!-- {G.MARKER_STANDDOWN} pr=13886" in fake.comments[-1][1]


def test_a_complete_claim_is_never_reopened(seam):
    """The control pair for every reopen: a PR that claims all six rows must be left alone.

    Without it, a guard that reopened on ANY closing keyword would pass every test above.
    """
    fake = seam(refs=[13886],
                prs={13886: _pr("Closes #13036 (rows V1–V6)\n", PARTIAL_MERGE)})
    assert _run() == G.RC_NOTHING
    assert fake.writes == []


def test_an_issue_that_declares_no_rows_is_unanswerable_not_flagged(seam):
    """A single-row issue: the arm cannot compare, so the guard abstains — and says so.

    This is the dominant live population — measured at this head over the 30 newest OPEN issues:
    **0** carry a ``## Satisfies`` checklist and **0** declare ≥2 row headings (re-measured after the
    population moved; the original reading was 0 and 1). Treating "cannot compare" as "partial" would
    put the guard on nearly every correct close, which is the bureaucracy this repo ranks as its own
    failure mode.
    """
    fake = seam(refs=[1200], prs={1200: _pr("Closes #13036\n", PARTIAL_MERGE)},
                issue_body="Fix the thing.\n\n## Done when\n- it works\n")
    assert _run() == G.RC_NOTHING
    assert fake.writes == []


@pytest.mark.parametrize("state,reason", [("OPEN", None), ("CLOSED", "NOT_PLANNED")])
def test_a_close_this_guard_cannot_act_on_is_a_no_op(seam, state, reason):
    """A re-run after our own reopen (OPEN), and a deliberate `NOT_PLANNED` close.

    The first is the idempotency that makes a redelivered event harmless; the second is the arm that
    keeps the guard off duplicate / won't-fix closures, where reopening is pure friction.

    ⛔ THE `OPEN` CASE CARRIES `state_reason=None` ON PURPOSE (review P3, #15887). With
    `state_reason="REOPENED"` the row could be satisfied by the `NOT_PLANNED` arm below it — delete
    the `state != "CLOSED"` early return and the parametrization still passed, so the row named an
    arm it did not test. `None` reaches the state check with no reason to fall through to.
    """
    fake = seam(state=state, state_reason=reason, refs=[13886],
                prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    assert _run() == G.RC_NOTHING
    assert fake.writes == []


# --- the second close ------------------------------------------------------------------------
@pytest.mark.parametrize("login", [MARKER_LOGIN, MARKER_LOGIN_REST])
def test_a_marker_in_either_api_spelling_is_the_guards_own_history(seam, login):
    """Both spellings count: `gh issue view --json comments` (GraphQL) says `github-actions`, the REST
    API says `github-actions[bot]`, and the tool READS the former.

    Listing only the REST spelling made `read_markers` recognise nothing in production, so both marker
    arms were dead and a second partial close was reopened again — unboundedly. Asserted from the
    observation, not from the constant: a complete marker posted by this login must be RECOGNISED
    (the close is already handled, nothing is written), not treated as a stranger's prose.
    """
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)},
                comments=[(login, f"<!-- {G.MARKER_REOPEN} pr=13886 claim=V1,V3,V4,V5,V6 -->")])
    assert _run() == G.RC_NOTHING
    assert fake.writes == []


def test_a_marker_naming_this_exact_close_is_defensive(seam):
    """Defensive arm, NOT the redelivery path: a redelivery is a no-op because the issue is OPEN.

    A redelivered `issues: closed` event returns at the `not-closed` early exit (the reopen made the
    issue OPEN), and a merged PR cannot close the same issue twice — so "marker names this exact
    close AND the issue is CLOSED again" is a state production does not produce. The arm stays so an
    unimagined state cannot double-write. The real redelivery witness is
    `test_a_close_this_guard_cannot_act_on_is_a_no_op` (state OPEN).
    """
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)},
                comments=[f"<!-- {G.MARKER_REOPEN} pr=13886 claim=V1,V3,V4,V5,V6 -->"])
    assert _run() == G.RC_NOTHING
    assert fake.writes == []


def test_a_different_partial_claim_after_a_reopen_stands_down_once(seam):
    """A NEW merge closes it again partially: the guard defers, says so once, and does not reopen.

    The state is `reopened` + a different claim, i.e. somebody merged again after reading (or without
    reading) the reopen. Reopening a second time is a guard arguing with a human decision, so it
    stands down — visible, once — and a further re-run is silent.
    """
    marker = f"<!-- {G.MARKER_REOPEN} pr=13886 claim=V1,V3,V4,V5,V6 -->"
    later_partial = "Closes #13036 (rows V1, V2, V3)\n"
    fake = seam(refs=[1300], prs={1300: _pr(later_partial, PARTIAL_MERGE)}, comments=[marker],
                closed_at=PARTIAL_CLOSE)
    assert _run() == G.RC_PARTIAL
    assert [c[:2] for c in fake.writes] == [["issue", "comment"]], (
        "standing down must NOT reopen — only the first close is reversed")
    assert f"<!-- {G.MARKER_STANDDOWN} pr=1300" in fake.comments[-1][1]

    again = seam(refs=[1300], prs={1300: _pr(later_partial, PARTIAL_MERGE)},
                 comments=[marker, fake.comments[-1]], closed_at=PARTIAL_CLOSE)
    assert _run() == G.RC_NOTHING
    assert again.writes == []


def test_the_SAME_claim_from_a_DIFFERENT_pr_is_a_second_close_not_a_re_run(seam):
    """⛔ A DIFFERENT PR LEAVING THE SAME ROWS UNMEASURED IS A SECOND CLOSE (review P2, #15887).

    `already-handled` keyed on the claim alone, so two PRs that both claim only `V2` produced a
    byte-identical claim key — and the second close was reported as a re-run of the first: rc 0, no
    comment, nothing said. But a redelivery cannot reach that arm at all (the guard reopens BEFORE
    it comments, so a genuine re-run sees an OPEN issue and takes the early return), so
    marker-present ∧ CLOSED always means somebody closed it again. The stand-down note is the whole
    reason that arm exists, and it was being shadowed.
    """
    marker = f"<!-- {G.MARKER_REOPEN} pr=13886 claim=V1,V3,V4,V5,V6 -->"
    fake = seam(refs=[1399], prs={1399: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)},   # same claim, new PR
                comments=[marker], closed_at=PARTIAL_CLOSE)
    assert _run() == G.RC_PARTIAL
    assert [c[:2] for c in fake.writes] == [["issue", "comment"]], (
        "a second close is deferred to: noted once, never reopened")
    assert "standing down" in fake.comments[-1][1]


def test_a_quoted_or_bare_marker_does_not_disable_the_guard(seam):
    """⛔ THE MARKER IS AUTHOR-SCOPED, OR ONE QUOTED LINE TURNS THE GUARD OFF (review P2, #15887).

    The marker string is printed in the module docstring and in the workflow header, so a comment
    QUOTING the guard is enough to plant a marker — and a bare one inserts itself as an empty claim,
    which pushed every later close down the stand-down arm (post a note, reopen nothing), permanently
    for that issue. Two controls: a marker from an account that is not the poster of record is prose,
    and a marker with no `pr=`/`claim=` is not a decision either. Both must leave the guard working.
    """
    bare = f"<!-- {G.MARKER_REOPEN} -->"
    complete = f"<!-- {G.MARKER_REOPEN} pr=13886 claim=V1,V3,V4,V5,V6 -->"
    for comments in (
            # ⛔ THIS CASE IS THE AUTHOR ARM'S ONLY WITNESS (review P2, #15887). A COMPLETE, WELL-FORMED
            # marker from an account that is not the poster of record: the payload rule accepts it, so
            # without `MARKER_AUTHORS` it counts as a decision and the guard stands down. Measured —
            # delete the author arm and this row is the one that reds; the bare-marker cases below all
            # pass either way, which is exactly why they cannot be the pin.
            [("someone-else", complete)],
            [("someone-else", bare)],
            [(MARKER_LOGIN, f"Run `<!-- {G.MARKER_REOPEN} -->` to see it.")],
            [(MARKER_LOGIN, f"<!-- {G.MARKER_REOPEN} pr=13886 -->")]):
        fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)},
                    comments=comments)
        assert _run() == G.RC_PARTIAL, comments
        assert [c[:2] for c in fake.writes] == [["issue", "reopen"], ["issue", "comment"]], comments


# --- failure modes ---------------------------------------------------------------------------
def test_a_failed_ROWS_read_is_rc2_and_never_reads_as_clean(monkeypatch, capsys):
    """⛔ THE ONE HOLE IN AN OTHERWISE FAIL-CLOSED TOOL (review P2, #15887).

    `read_scope` catches its own `Unmeasurable` and returns `{issue: None}` so one bad ref cannot
    abort a sweep — and `classify_partial_close` then counts `unread` and reports NO finding. The
    writer discarded both, so a rate-limited SECOND read (the state read succeeded, the rows read did
    not) fell into the `not flagged` arm: rc 0, GREEN in the workflow, and a detail sentence claiming
    a comparison against "the issue's own artifacts" that never happened. ONE arm stops it — the
    `scope.get(issue)` refusal in `evaluate`, which is the same condition the reader's `unread`
    counter is derived from. A second guard over that counter was removed (@e93c5ec632): it had no
    mutant that could redden it alone, so `stats` is deliberately discarded.
    """
    fake = FakeGh(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    real = fake.__call__

    def fail_only_the_rows_read(args, timeout=60):
        if list(args)[:2] == ["issue", "view"] and "body,comments" in args:
            raise G.lint.Unmeasurable("gh issue view -> rc=1: rate limited")
        return real(args, timeout)

    monkeypatch.setattr(G.lint, "_gh", fail_only_the_rows_read)
    assert _run() == G.RC_UNMEASURED
    assert fake.writes == []
    err = capsys.readouterr().err
    assert "UNMEASURED" in err


def test_an_unreadable_issue_is_rc2_and_writes_nothing(monkeypatch, capsys):
    """A `gh` failure is UNMEASURED, not "nothing to do" — and it must not half-apply a reopen."""
    calls: list[list[str]] = []

    def boom(args, timeout=60):
        calls.append(list(args))
        raise G.lint.Unmeasurable("gh issue view -> rc=1: rate limited")

    monkeypatch.setattr(G.lint, "_gh", boom)
    assert _run() == G.RC_UNMEASURED
    assert [c[:2] for c in calls if c[:2] in (["issue", "reopen"], ["issue", "comment"])] == []
    err = capsys.readouterr().err
    assert "UNMEASURED" in err and "rate limited" in err


def test_a_failed_comment_after_a_successful_reopen_does_not_claim_nothing_was_written(
        seam, capsys, monkeypatch):
    """`act()` reopens BEFORE it comments, so a failed comment is a failure AFTER a mutation.

    The rc=2 line used to say "the issue's state was NOT verified and nothing was written" — false on
    the one path that can produce it: the issue IS open at that moment, and the red run's message is
    the only place the operator would learn it. The message is now worded from what actually ran.
    """
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    real = fake.__call__

    def fail_only_the_comment(args, timeout=60):
        if list(args)[:2] == ["issue", "comment"]:
            raise G.lint.Unmeasurable("gh issue comment -> rc=1: 422 Validation Failed")
        return real(args, timeout)

    # `monkeypatch`, not a bare assignment: CI runs `--dist loadscope`, so a worker is reused across
    # modules and a leaked `_gh` would feed canned payloads to an unrelated later module.
    monkeypatch.setattr(G.lint, "_gh", fail_only_the_comment)
    assert _run() == G.RC_UNMEASURED
    assert [c[:2] for c in fake.writes] == [["issue", "reopen"]], "the reopen DID happen"
    err = capsys.readouterr().err
    assert "WAS REOPENED" in err, err
    assert "nothing was written" not in err, (
        "a failed comment follows a successful reopen — the message may not say nothing was written")


def test_dry_run_decides_but_writes_nothing(seam, capsys):
    """`--dry-run` is the mode that makes the wording reviewable before an issue is touched."""
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    assert _run(argv=("--dry-run",)) == G.RC_PARTIAL
    assert fake.writes == []
    out = capsys.readouterr().out
    assert "dry-run: nothing written" in out and "V1, V3, V4, V5, V6" in out


def test_json_and_annotate_are_refused_together(seam, capsys):
    """⛔ TWO STDOUT SURFACES, ONE STREAM (review P3, #15887 round 5).

    `--json` documents "one JSON document"; the runner consumes `::notice` from stdout. Passing both
    therefore produced a stream that is not JSON (`Extra data: line 23 column 1`) — a contract defect
    the tests could not see because they never combined the flags. The notice cannot move to stderr
    without stopping being a notice, so the pair is REFUSED rather than resolved in silence.
    """
    seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    with pytest.raises(SystemExit) as refused:
        _run(argv=("--json", "--annotate"))
    assert refused.value.code == 2                      # argparse's usage error
    assert "not allowed with" in capsys.readouterr().err


def test_json_reports_the_outcome_and_the_rows(seam, capsys):
    """One JSON document, so a caller can act on the verdict without parsing prose."""
    seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    assert _run(argv=("--json", "--dry-run")) == G.RC_PARTIAL
    payload = json.loads(capsys.readouterr().out)
    assert payload["outcome"] == G.REOPENED
    assert payload["flagged_pr"] == 13886
    assert payload["unclaimed"] == ["V1", "V3", "V4", "V5", "V6"]
    assert payload["dry_run"] is True


def test_the_actions_notice_never_claims_a_reopen_that_did_not_happen(seam, capsys):
    """⛔ A RUN LOG MAY NOT ASSERT A MUTATION THE RUN DID NOT MAKE (review P3, #15887).

    The workflow step used to print `— reopened` for every rc 3, and rc 3 covers the stand-down too,
    which reverses nothing. The outcome-specific line therefore lives in the TOOL (the only surface
    that knows the outcome) and the step no longer speaks. Asserted as the negative — the stand-down
    must not carry the reopen claim — because that is the falsehood, not the wording.
    """
    marker = f"<!-- {G.MARKER_REOPEN} pr=13886 claim=V1,V3,V4,V5,V6 -->"
    seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)}, comments=[marker])
    assert _run(argv=("--annotate",)) == G.RC_NOTHING          # same PR + same claim ⇒ already handled
    assert "::notice" not in capsys.readouterr().out

    seam(refs=[1399], prs={1399: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)}, comments=[marker])
    assert _run(argv=("--annotate",)) == G.RC_PARTIAL          # a second close ⇒ stand down
    out = capsys.readouterr().out
    assert "STOOD DOWN" in out and "REOPENED" not in out

    seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    assert _run(argv=("--annotate",)) == G.RC_PARTIAL
    assert "REOPENED" in capsys.readouterr().out

    # ⛔ AND A DRY RUN IS A THIRD STATE (review P3, round 4): the notice branched on the outcome
    # alone, so `--dry-run --annotate` announced a REOPEN on a run that wrote nothing — the same
    # falsehood one branch over, on the surface documented as the workflow's.
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    assert _run(argv=("--annotate", "--dry-run")) == G.RC_PARTIAL
    out = capsys.readouterr().out
    assert fake.writes == []
    assert "REOPENED" not in out and "WOULD be reopened" in out


def test_the_reopen_precedes_the_comment(seam):
    """ORDER IS THE SAFETY PROPERTY, not a preference.

    The marker that makes a re-run idempotent lives in the comment. Posting it BEFORE a reopen that
    then failed would tell the next run "already handled" over an issue that is still closed — a
    fail-open. Reopen first, explain second: a failed comment leaves an issue that is OPEN with a red
    run, which is visible, instead of one that is CLOSED behind a stale marker, which is not.
    """
    fake = seam(refs=[13886], prs={13886: _pr(PARTIAL_PR_BODY, PARTIAL_MERGE)})
    assert _run() == G.RC_PARTIAL
    verbs = [c[1] for c in fake.writes]
    assert verbs == ["reopen", "comment"], fake.writes


# --- the mount ------------------------------------------------------------------------------
def test_the_guard_is_mounted_on_a_workflow_that_runs_and_grants_the_write():
    """An unmounted writer is the defect this issue is about, one layer up.

    #10597's lesson applies doubled here: the reader was mounted on a `disabled_manually` workflow
    and advised nobody for five days. A writer mounted on a workflow that never runs looks exactly
    like a writer that found nothing — and this one is the ONLY surface that reverses a partial
    close, so its absence is silent by construction.
    """
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / "partial-close-guard.yml")
                         .read_text(encoding="utf-8"))
    triggers = doc.get("on") or doc.get(True)
    assert "issues" in triggers and "closed" in triggers["issues"]["types"]
    assert doc["permissions"]["issues"] == "write", (
        "reopening needs `issues: write`; without it the guard fails on its only write")
    steps = [s for job in (doc.get("jobs") or {}).values() for s in (job.get("steps") or [])]
    mount = [s for s in steps if "partial_close_guard" in json.dumps(s)]
    assert len(mount) == 1, [s.get("name") for s in steps]
    assert mount[0].get("continue-on-error") is not True, (
        "a guard that cannot verify a close must red, not go green: the issue may be wrongly closed")
    assert "ensure gh" in json.dumps(steps), "the #9018 contract step is missing"
