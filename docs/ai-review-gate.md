---
title: "AI Review Merge Gate"
type: engineering
domain: capability
doc_status: live
created: 2026-08-30
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: ai-review-gate
ownedBy: epistemic-team
---

# AI Review Merge Gate

`ai-review-gate` **is** a branch-protection required status context on `main`, and an
ENTRY condition of the Mergify merge queue, as of 2026-09-29 (#5433). Verified: the live
required contexts are `pricing-artifact`, `docs`, `test-isolation`, `license-surface`,
`legal-e2e`, `python-ci-gate`, `ai-review-gate`, and `.mergify.yml` names
`- check-success=ai-review-gate` in `queue_conditions`. Entry is evaluated against the
**author PR head** — where this check actually reports — while the synthetic
`mergify/merge-queue/*` batch deliberately PASSES instead of being evaluated (#5426), so
naming it at entry cannot deadlock the queue.

Because a required check must also appear in the config guard's record
(`docs/ci/required-contexts.json`), the queue condition and the record's re-cut must move
together: the guard's clause-(iv) agreement sub-check reds if the config and the record
disagree (it is active under `merge` injection). I1 itself — the config's check names vs the
**live** required set — is read only by `--live` (admin credential), and no workflow runs it,
so the live half is a deliberate step rather than something CI keeps in sync.

⚠️ **Qualified by #3091:** the check is required, its *harness* is not. Because the gate is
`pull_request_target`, a PR that weakens it is evaluated by the base revision; with a recorded
marker it can merge while the `AI review gate shell harness` step of `ci.yml`'s `repo-harnesses` job is red-but-unrequired, after which the weakened
required check reports Success on later PRs. The enforcement therefore holds only while the gate
itself is uncompromised — that detection is #3091's open item.

Before #5433 none of that was true — the check was not required and no queue condition
named it, so nothing on the server-side merge path acted on its conclusion: the enforcers
were all local (the rail `scripts/admin-merge.sh`, which computes the failing set and
refuses on a red; `scripts/atomic-land.sh`; and the `review-enforcer` extension). The check
still ran and read the body; a merge through the queue, or a bare `gh pr merge`, carried an
unreviewed (or review-invalidated) tree to `main` because no step consulted that verdict. The
entry condition closes that path.

## How it works

- The `code-review` skill runs its review gate on the PR.
- When clean, the review is recorded and evidence is posted to the PR body by
  `record-review.sh`. The producer half of #1224 will ALSO post the same signed
  marker to a PR comment (see the #1224 "Producer status" note below):

  ```text
  review recorded: reviews/<PR>.json verdict=clean @ <full-sha> (<owner/repo>) sig=<hmac>
  review recorded: reviews/<PR>.json verdict=clean @ <full-sha> diff=<sha256> (<owner/repo>) sig=<hmac>
  ```

  The second form is emitted when the PR diff can be fetched from the REST
  API and the stale-sha guard has not degraded the record to the legacy
  sha-only shape (the `--force-stale` and head-fetch fail-open arms — see
  "What the diff-match path does and does not verify" below).
  The `diff=<sha256>` segment is optional (added producer-side by #2982)
  and is part of the SIGNED text — it binds the review to the PR's three-dot
  diff, so a review stays tied to the reviewed artifact rather than only the
  commit sha. It is **defined** to be the post-normalization digest (#1362);
  today's deployed producer still emits the raw digest — see the
  producer-status note below. The gate must accept BOTH shapes: a
  regex that omits the optional segment rejects every correctly-signed
  post-#2982 marker before the HMAC check is ever reached (#3076).

  > **Producer status.** The `diff=` form ships in the producer half of #2982
  > (`record-review.sh` in agent-infra, PR #767), which **is deployed** (merged
  > 2026-09-23; the installed `~/.pi/agent/scripts/record-review.sh` is
  > byte-identical to agent-infra `main` and emits `diff=<raw sha256>` on its
  > normal path). The
  > **raw** digest is therefore the live stale-sha carry-forward arm; the
  > **normalized** digest stays inert until the #1362 producer half
  > (agent-infra#1431) lands *and* the farm refreshes
  > `scripts/lib/diff-normalize.py` — see the binary carve-out below.

- The `ai-review-gate` workflow (`.github/workflows/ai-review-gate.yml`,
  `pull_request_target`) recomputes the HMAC signature with the
  `AI_REVIEW_GATE_KEY` repo secret (the agent machine holds the same key at
  `~/.pi/agent/.ai-review-gate-key`). A marker is accepted when EITHER its
  signed `@ <sha>` is the PR's current head, OR its signed `diff=<sha256>`
  equals the diff hash the gate computes live from the GitHub REST API for
  this PR. The diff-match arm fails closed: if the live diff hash cannot be
  computed (API blip, missing `gh`/`openssl`/`python3`), a *stale-sha* `diff=` marker is
  not accepted. The gate computes TWO digests from the same fetched bytes and
  accepts a marker whose signed `diff=` equals EITHER — the normalized digest
  (#1362) or the legacy raw digest, so existing markers keep working. A marker
  whose `@ <sha>` matches the current head still passes on the sha-match path
  regardless — that binding is the stronger, pre-#2982 claim, so its `diff=`
  field (if present) is never matched against the live diff.

  **A third arm: the PATCH projection (#4255).** When neither rule above finds
  an acceptable marker, the gate asks a narrower question — *is the change this
  PR AUTHORED still the change a reviewer approved?* — and accepts a marker whose
  **patch projection** equals this PR's live patch projection. The projection
  keeps the `diff --git`/`---`/`+++` lines, every mode/rename/copy/similarity
  line, every `+`/`-` line BYTE-EXACT (including whitespace), `\ No newline`
  markers, and each hunk's frame with its enclosing-scope heading (`@@ def f():`)
  — and drops blob `index` ids, hunk line numbers and counts, and hunk CONTEXT
  lines. Those are exactly the fields a **base advance** rewrites while the
  reviewed change is untouched, which is why a refreshed branch used to demand a
  fresh 20–40 minute review for a diff nobody changed. Every field the arm
  promises to KEEP is pinned as its own vector — `PP_NONL` (the
  `\ No newline at end of file` marker), `PP_MODE` (a hunk-less mode/binary entry,
  whose `index` line IS the content) and `PP_CRLF` (CRLF bytes) included — and
  each is asserted to project to its OWN digest, so a refactor that drops a field
  reddens instead of making two different changes project identically.

  **It is entered when no ACCEPTABLE marker exists** — not when no marker-SHAPED
  line exists. A PR-body line that merely matches the marker shape is a
  *candidate* before its signature is checked, and the body is author-writable,
  so it costs nothing to paste one whose 64-hex `sig=` does NOT verify (a pasted
  marker, one signed with a rotated/personal key, one edited after signing).
  Gating the arm on "no candidates" let one such head-bound line suppress the
  whole arm and report an `HMAC mismatch` instead — sending you to fix a key that
  is fine, for a review you were never owed. The guard is now "no candidate's
  signature verifies": a local HMAC, no extra API call, and it can only ADD
  evidence (harness case `(t27)`, both directions).

  **The patch arm requires a BASE ADVANCE — it does not carry across a rewrite and it
  does not carry across new authored commits.** Three checks, all fail-closed:

  1. **Reachability.** `compare/<the marker's signed @ sha>...<this PR's head>` must
     answer `ahead` (and not a truncated page): the reviewed commit is still reachable
     from the head. A base advance by **merge** (`gh pr update-branch`, or merging
     `origin/main` into the branch) keeps it reachable. A **force-push / rebase /
     amend** rewrites it out of the history and the gate answers `diverged`: the carry
     is refused and the log says the branch was *rewritten*.
  2. **What was added.** Every commit the branch gained after the reviewed sha — i.e.
     every head-side commit the **base does not already contain** — must be a **merge
     commit**. A `git commit` after the review is not a base advance, however
     reachable it is.
  3. **If the graph cannot be read** (API failure, a page that lists fewer commits
     than it claims, a count that does not match the number of SHAs actually
     rendered, or an answer of a different SHAPE — absent or non-numeric counts, a
     status outside `ahead`/`behind`/`diverged`/`identical`), the arm refuses and the
     log says the read FAILED and to re-run — it does not guess.
     ⛔ The SHAPE and ARITY halves are checked **before** the answer is interpreted:
     the counts used to default to `0`, so a differently-shaped answer read as a
     consistent page (`0 == 0`) and skipped checks 1–2's dependants entirely, leaving
     a post-review authored commit carrying on `status=ahead` alone. `presence, then
     arity, then meaning` is what closes that — the reviewed and branch-side SHA
     lists must each render exactly as many entries as their count claims, so `0`
     always means an EMPTY list rather than a list that was never rendered. A page that
     says `ahead` with ZERO commits between two different shas is SELF-CONTRADICTORY
     (GitHub cannot render it) and is refused for that reason too, so a changed
     expression rendering literal zeros cannot skip the authored-commit loop; and an
     unrecognised status is reported as an UNREADABLE graph, not as a rewrite, which
     would send you to buy a 20–40 minute re-review for an API blip (harness cases
     `(t32a)`–`(t33)`). The workflow header names, guard by guard, which row pins it — and
     which guards are NOT individually pinned at all: the numeric-presence check is MASKED
     (removing it reddens nothing, and removing it together with the arity check reddens
     `(t32d)` only, because a further guard still refuses), and the empty-parse arm, the
     branch-side numeric-presence check and `[ -z "$p_bside" ]` are SUBSUMED — the last one
     has no row of its own and is observable only inside `(t30)`'s joint mutation.
     `(t32f)` strips five guards together for its own fixed fixture — only the reviewed-side
     numeric presence has no row that pins it alone; the other four are pinned separately —
     which is why a single deletion there LOOKS green. ⛔ The
     ATTRIBUTION LIST quotes no tally and no PASS total — those drift as rows are added, so
     it names guards and the mutation is re-runnable. (Prose elsewhere may still mention the
     outcome of a specific one-off measurement; no such number is load-bearing here.)

  ⛔ Checks 1 and 2 are not decoration, and check 1 alone was not enough. Measured on
  this rule, end to end, each `passed via PATCH match` with the anchor reproducing
  perfectly: a **force-push** that kept the reviewed `+`/`-` lines and moved them
  within one scope (**no base advance at all**); and an **ordinary commit** on top of
  the reviewed sha that relocated the same lines ACROSS an existing guard — so the
  statement now runs where it used to be unreachable, with rules (a)/(b) correctly
  refusing and rule (c) carrying. The anchor proves where the *reviewed* bytes came
  from; it says nothing about the live branch, so it cannot bound either. Harness
  `(t22)` (rewrite) and `(t23)` (authored commit, with a differential pair AND a
  mutation) pin them.

  ⛔ **The patch arm cannot mint evidence.** It is consulted only after the
  marker's own signed `diff=` has been REPRODUCED by the gate: it fetches
  `compare/<current base>...<the marker's signed @ sha>`, normalizes those bytes,
  and requires the result to equal the marker's `diff=` (the **anchor**). A
  patch match with a wrong anchor is a refusal. Nothing here relaxes the
  sha-match or the diff-match arm, and the green path pays no extra API call.

  **What the patch arm does NOT do.** Its residual is narrower than "position
  blind" but it is not zero, and it is declared rather than hidden:

  - **A relocation into a scope whose heading TEXT is unchanged** (the same function
    signature repeated at two places, two duplicate markdown headings, two
    letter-initial lines in a driverless text file) still projects identically — the
    frame is a STRING, not a position (pinned by `(t20b)`, which also pins that the
    shape checks below DO refuse it once the branch gained a non-merge commit or its
    history was rewritten). What is left is a **merge** whose conflict resolution
    relocates the author's own lines between such scopes.
  - **A relocation whose hunk LINE NUMBERS are the only thing that moved** is carried
    by **rule (b)**, not by this arm — the normalized binding digest drops hunk
    numbers by design (#1362), so such a pair is diff-identical and rule (c) is never
    consulted. That is a pre-existing property of the binding normalizer, unchanged
    here, and it is NOT bounded by rule (c)'s shape checks. `(t20b)` deliberately
    differs in a CONTEXT line so the row tests rule (c) rather than passing through
    this path (a first version of it did not, and stayed green with the patch arm
    disabled — measured).
  - **A base advance that rewrites the hunk's enclosing-scope heading** — git
    derives the heading from the last preceding line matching its default
    funcname pattern (`^[A-Za-z_$]` per gitattributes(5): a line beginning with a
    letter, `_` or `$`), so inserting such a
    line above the change (any markdown/text file, or a new `def` above the
    edited one) changes it — **refuses** the carry. That is an **over-block**: a
    false RED, never a pass, and it costs a fresh review on a diff nobody
    changed. It is measured and pinned by `(t28)`, and its refusal is audible
    (`the ANCHOR held`, pinned by `(t25)`) so the log does not read as a silently
    changed diff. The same happens when a base advance re-groups the PR's hunks. The
    heading is kept anyway because a position-blind projection accepts a change
    that was **moved**, which is the direction a gate must not fail in. A relocation
    whose heading TEXT changes is refused (pinned by `(t20)`); the unchanged-text case
    is the first bullet above. No position-bearing frame can close that: each side
    carries one hunk, so an ordinal matches too, and a pre-image line number is the
    base-move-sensitive datum the projection exists to drop.
  - A marker minted with the producer's **legacy raw** digest cannot be anchored
    (the anchor reproduces the normalized digest) and is refused — fail-closed,
    pre-change behaviour, and no harness fixture covers that population.

  The pass message names which arm fired: `passed via PATCH match` (this one),
  `passed via diff match` (the digest arm), or the head-bound message.

  **The producer half is a cross-repo contract, and the harness measures it.**
  The same projection is produced by agent-infra's
  `scripts/lib/diff-normalize.py --patch-only` for `record-review.sh`'s
  `patch_dimension_carry` — **once `agent-infra#4261` lands**: `main` today still
  emits the frame-less shape, so until that PR merges the two sides disagree on
  every hunk-bearing entry and this gate is the STRICTER half (see the workflow
  header's declared divergence). Nothing in the fleet compares a producer digest
  with a consumer digest at runtime, so drift between the two halves is invisible
  until someone recomputes the pinned literals — which is how the position-bearing
  frame could be quietly reverted. The harness therefore probes a local producer
  (via `AGENT_INFRA_PATH` or `~/.pi/agent/scripts`) and reports five distinct
  outcomes: agree is a PASS; a **producer that fails to run** is its own named
  non-pass (its exit code is probed on every input the section reads — a crash
  also emits no `@@` line, so absorbing it as "the old shape" would hide the
  drift most worth seeing); a producer that **exits 0 and produces no output** is
  named separately (a zero-byte projection is the empty-digest hazard, not an old
  frame); the pre-#4261 frame-less shape is a named SKIP; and a
  position-bearing mismatch is a FAIL. A box with no producer says agreement was
  **not measured** and never claims a pass.

  **Two channels (#1224).** The marker is read from the PR body AND from the
  PR's issue comments, because the body is a mutable field any later legitimate
  edit rewrites — a body-only copy reddens this check on a review that genuinely
  happened. Channel membership is NOT a trust boundary: the HMAC over the marker
  text is what makes it unforgeable, the head/diff binding rules are identical
  for both channels, and comment admission is narrowed to repo-affiliated
  authors (`OWNER` / `MEMBER` / `COLLABORATOR`). A failed comment fetch fails
  closed: it can never turn an unreviewed PR into a pass, and the verdict then
  reports `comments=NOT-READ` so a reader can see the comment side was never
  examined.

  > **Producer status.** The producer half (agent-infra#1224) is **not deployed**:
  > measured on 2026-10-02, the installed `~/.pi/agent/scripts/record-review.sh`
  > contains no comment-posting code and agent-infra `main` carries no
  > `PR_EVIDENCE_COMMENTS_JQ`, so **no PR comment carries a marker yet** and this
  > channel changes nothing on its own. The gate is the *consumer* half; it reads
  > the channel the moment a producer starts writing to it, which is why the two
  > halves can ship in either order.

## Why the diff, not just the head sha (#2982)

Branch protection on `main` has `strict: false` (verified 2026-09-29), so a PR branch is
not *required* to be up to date with `main` before merging — a rebase or
`gh pr update-branch` is a convenience here, not a precondition. The diff-key still earns
its place, because it is what makes the evidence survive a head move when one happens:
updating the branch inserts a merge commit and moves the head, but the PR's three-dot
diff is byte-identical **whenever `main`'s
advancement did not touch a file the PR also changes** (if it did, the hunk
context/blob ids change and the evidence is genuinely stale, so a re-record is
correct). With evidence keyed only to the head sha, even an untouched
diff invalidated a still-correct verdict,
so a green PR could never reach a terminal mergeable state under `strict: true` (the
setting this repo does not use). Keying evidence to
the diff lets the verdict carry forward across a merge-only update. A change
that actually changes the reviewed diff still invalidates it.

The producer half (agent-infra PR #767, **deployed**) also carries a verdict
forward itself: asked to record a now-stale sha whose diff is unchanged from
what was recorded, it re-records against the current head, and it refuses a
stale sha whose diff changed (exit 3). It emits `diff=<raw sha256>` today; the
normalized digest appears only once agent-infra#1431 lands and the farm
refreshes `scripts/lib/diff-normalize.py` — see the producer-status note above.

Both the producer and the gate hash the bytes returned by the REST API
(`Accept: application/vnd.github.v3.diff`) — never a local `git diff`, whose
output would not byte-match the API's. The gate normalizes those bytes before
hashing (#1362, below); the producer hashes them RAW until the #1362 producer
half (agent-infra#1431) lands and the farm is refreshed — see the
producer-status note above.

### Diff normalization (#1362)

A base move (`git rebase`, `gh pr update-branch`) rewrites the `index
<old>..<new>` lines and the `@@ -a,b +c,d @@` hunk headers **even when every
changed line is byte-identical**, so a digest over the raw bytes stops matching
a still-correct verdict and forces a fresh review. Measured on a real BEHIND PR
(#4841): the two revisions were the same 137,767 bytes with exactly six lines
different — four hunk headers and two `index` lines. `git patch-id --stable`
matched; the shipped raw digest did not, and the reviewed PR was refused. The
owner ruling (2026-09-23) is to compute the digest over a **normalized** diff.

The normalization is a signed cross-repo contract with
`record-review.sh` / its `scripts/lib/diff-normalize.py` (agent-infra#1362);
both sides MUST implement exactly the same predicate below (the producer half
is agent-infra#1431 — if the two halves diverge, every freshly-signed marker
stops matching fleet-wide, the #3076 shape). Process the diff **entry-scoped**
(entry boundaries are `^diff --git ` lines), as lines (split on `\n`, preserve
the final line's trailing-newline state):

1. **Drop** an `^index [0-9a-f]+\.\.[0-9a-f]+( [0-7]{6})?$` line **only when its
   entry contains at least one hunk line** (`^@@ `).
2. **Keep** the `index` line **verbatim** when the entry contains **no** hunk
   line — a binary entry (`^Binary files .* differ$` / `^GIT binary patch$`) or
   a hunk-less empty-file add/delete.
3. **Rewrite** every
   `^@@ -([0-9]+)(,([0-9]+))? \+([0-9]+)(,([0-9]+))? @@(.*)$` to
   `@@ -0,<old-count> +0,<new-count> @@<heading>`, each count defaulting to `1`
   when its group is absent (`@@ -5 +5 @@` means one line each) — this applies
   to every entry.
4. Every other line passes through unchanged.

The contract sentence: **drop the `index` line exactly when the hunk content
already carries the change.**

> **Binary carve-out (amendment to the 2026-09-23 ruling).** A binary entry has
> no hunks and `Binary files … differ` carries no content, so its `index` line
> is the **only** content-bearing field. Dropping it made two *distinct* binary
> revisions normalize identically: review binary v1, sign the marker, swap in
> v2, and the gate **accepted** an unreviewed binary — a fail-open.
> The amendment is required by the ruling's own rationale ("the `index` line is
> redundant with hunk content" — false precisely when there is no hunk content)
> and is recorded on agent-infra#1362, comment 5806797023. The producer must
> mirror it with the **same hunk-presence predicate** (agent-infra#1431) — a
> binary-marker-presence predicate would diverge on a hunk-less *non-binary*
> entry (the empty-file add/delete in step 2).

Hunk **content**, hunk **counts**, and the `diff --git` / `---` / `+++` / mode /
rename / binary lines and section heading are deliberately **not** normalized —
counts derive from content, so they move only when content moves. The
transformation needs has-this-entry-seen-a-hunk state, so it is a line filter
**with state** (the consumer uses an inline `python3` block mirroring the
producer's `split("\n")` / `"\n".join(…)`; a stateless `sed` one-liner cannot
express it). Never use `git patch-id`: `--stable` and the default both
**ignore whitespace**, so a whitespace-only change would carry a stale verdict
forward (a false accept). sha256 over normalized bytes does not.

The gate computes **both** digests from the same fetched bytes and accepts a
marker whose signed `diff=` equals either (the digest arms; the patch arm above
is separate and additionally anchored on that same `diff=`):

- `live_diff_hash_norm` — the normalized digest, for markers a post-#1362
  producer emits; and
- `live_diff_hash_raw` — the legacy raw digest, for **every** marker already
  recorded.

The legacy arm is mandatory: without it every existing marker breaks and the
check reddens fleet-wide. This is a **consumer-first land order** —
the gate is safe to land before or after the producer, and changes nothing
until the producer starts emitting the normalized digest.

### What the diff-match path does and does not verify

The gate cannot tell **which revision** the reviewer saw. It verifies only that
the marker is signed and that the signed `diff=` equals this PR's diff at check
time. The binding between a recorded sha and the diff actually reviewed is
enforced by `record-review.sh`'s stale-sha guard, not by the gate.

The producer half (agent-infra PR #767) is deployed and closes this gap
producer-side (agent-infra#784, closed): in the `--force-stale` and head-fetch
fail-open arms `record-review.sh` drops the diff binding (`DIFF_HASH=""`), so
the marker degrades to the legacy sha-only shape and rule (b) cannot carry it —
the gate still cannot tell which revision a reviewer saw (see the note above).

Do **not** "fix" it here by requiring the recorded sha to be an ancestor of the
current head: this repo's documented refresh path is `git rebase origin/main` +
`git push --force-with-lease`, which rewrites the sha while keeping the
three-dot diff byte-identical whenever the rebase does not have to reconcile
`main`'s changes into the PR's files. An ancestor bound would reject exactly
the carry-forward case #2982 exists for and re-create the deadlock.

### Tests

The gate's shell logic runs inline in the workflow (this workflow has no
checkout step, so it cannot reference a repo script), so
`.github/scripts/ai-review-gate.test.sh` **extracts the `run:` block verbatim**
and drives it with a stubbed `gh` and a fabricated HMAC key. It also asserts the
non-runtime invariants — the job carries no
`if:`/`needs:`/`continue-on-error:`, the trigger stays `pull_request_target`
with no `paths:` filter, the permissions still grant `pull-requests: read`, and
the step declares `GH_TOKEN`.

The harness is wired into `ci.yml` as the `AI review gate shell harness (#2982)` step of the `repo-harnesses` job (it was `ai-review-gate-tests`). That step is **not
(yet) a required check**, so a red harness does not block a merge — see #3091 to
add it to branch protection.

### `GH_TOKEN` is required in the workflow (#2982)

The gate's `gh api` calls only work if the step declares `GH_TOKEN`. `gh`
**refuses to run inside GitHub Actions** without it:

```text
gh: To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN environment variable.
```

The step sets `GH_TOKEN: ${{ github.token }}` (least privilege — it honours the
workflow's `permissions:` block, `contents: read` + `pull-requests: read`, which
is what reading a PR diff needs). If that line is ever removed, the live diff
hashes (`live_diff_hash_norm`/`live_diff_hash_raw`)
becomes permanently empty and the diff-match path silently degrades to dead
code: a legitimately carried-forward verdict is then rejected as stale, and the
error message misreports a static misconfiguration as a transient API blip.
Because the test harness stubs `gh`, no runtime test can catch this — the
harness asserts the `GH_TOKEN` declaration statically for exactly that reason.

## Recording a review

```bash
record-review.sh <PR> <full-40-hex-head-sha> clean <owner/repo>
# verdict: clean | clean-micro
```

The marker is HMAC-signed, so a body edit cannot forge it. If the PR head
moves after a record because of new review-fix commits, re-run the code-review
skill and re-record at the new head. If it moves only because the branch was
updated against `main` — whether by a merge commit or by a rebase plus
`--force-with-lease` — the three-dot diff is unchanged and the recorded
evidence remains valid **for this check**.

> The local `review-enforcer` extension keeps its own, head-bound merge gate, so
a plain local merge is still blocked after a merge-only update. That is tracked
as agent-infra#1351, not fixed here.

## When the gate goes red

The gate distinguishes the failure causes in its `::error::` output, so the fix
is unambiguous:

| Message says | Cause | Fix |
|---|---|---|
| `No AI review evidence found` | no admitted marker in the PR body or in its comments; when the comment read FAILED the message ends `body.` and a `NOTE` says the comment side was not examined | run `record-review.sh` |
| `is UNSIGNED` | marker has no ` sig=<hmac>` segment at all | re-record with a key configured |
| `was recorded for '<other>', not …` | marker is bound to a different repo | re-record for this repo |
| `was found for <other>, not for <repo>` | marker is STALE **and** bound to a different repo | re-record for this repo |
| `normalises to an empty value` | the configured secret is whitespace-only, so the HMAC key would be the empty (public) string | set a real `AI_REVIEW_GATE_KEY` |
| `HMAC mismatch` | key or signed text differs; prints `sha256` prefixes of the text it checked | compare the prefix with the recording machine, then re-record |
| `is stale` | marker is for another head sha, and its `diff=` is absent, could not be hashed live, matches neither the normalized nor the raw digest, AND its patch projection does not match this PR's — or one of rule (c)'s preconditions refused. Check the run log for `passed via PATCH match`: if that line is present the gate DID carry, and the red you are reading is from a different job | re-run the review and re-record at the new head. ⛔ Before treating a red here as a gate bug, read the log for one of the FIVE `::warning::` lines rule (c) emits: **three** name a *declared*, deliberate refusal (branch rewritten / a non-merge commit after the review / the ANCHOR-held over-block), **one** is a TRANSIENT read failure whose action is "re-run, do not re-record", and the last is the PROBE CAP — `stopped after N distinct SIGNED patch probes`, which can cost the carry on a PR with many recorded reviews; **`is NOT an ancestor of this PR's head`** — the branch was force-pushed/rebased/amended rather than advanced, so a carry would approve a history this branch no longer has; **`gained a NON-MERGE commit after the reviewed sha`** — the PR's own content changed after the review, which is not a base advance; **`could not READ this PR's commit graph`** — a FAIL-CLOSED refusal, not evidence the review is stale: **re-run the job first**, the carry may still apply; **`the ANCHOR held`** — the reviewed bytes were reproduced but the authored change still differs, which is either new content (a fresh review IS owed) or the declared OVER-BLOCK where a base advance rewrote the hunk's enclosing-scope heading. ⛔ If NONE of them is present, **re-run the job first**: several failure arms are SILENT and fail-closed by design — the base-sha read (`p_base` not 40-hex), the reviewed-diff `compare` fetch (failed, empty, or no `diff --git`), an ANCHOR mismatch, and an empty projection all refuse without a warning, and a marker minted with the producer's legacy **raw** digest lands here too (refused by design, see the residual list above). Only a RE-RUN that still refuses, on a base advanced by **merge**, with nothing you authored changed, is a bug in this gate — not a missing review |
| `NO marker in this PR's body[ or its admitted comments] is bound to <head>` | the stale verdict, stated as what it examined: `or its admitted comments` appears only when the comment channel was actually read. It prints `candidate marker(s): N` (with their shas), the channel the last candidate came from, the head it expected, and the provenance of BOTH sources (`body=<rest-live\|event-snapshot>`, `comments=<read\|NOT-READ>`) | if `body=event-snapshot` the run judged a body frozen at the event, so re-run the check before acting — a record posted afterwards is invisible to it; if `comments=NOT-READ` the comment side was never examined; otherwise re-record at the head |
| `the LIVE body could not be used (…)` | the run fell back to the event payload: the REST read failed, or it succeeded and returned an empty body | re-run the check before acting on the verdict; the evidence may still be valid |
| `live diff hash could not be computed` | the REST diff fetch failed; a `diff=` marker fails closed rather than carrying forward | re-run the job once the API is reachable — the evidence may still be valid |
| `carries no well-formed 40-hex recorded sha` | marker's `@` field is not a full sha | re-record with a full 40-char head sha |
| `malformed marker` | signed, but the line shape drifted from what this gate accepts | update the gate/producer together |
