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
`legal-e2e`, `python-ci-gate`, `ai-review-gate`, `secrets (gitleaks)` and
`dependencies (dependency-review)` (#15291 promoted the last two to enforcement; the
record of the set is `docs/ci/required-contexts.json`, whose witness fields are written by
`tools/mergify_config_guard.py --live` (then `--recut` for `gate_digest`/`emitters`), and
which `.github/scripts/check-required-set.py --live` ASSERTS against the live protection —
it reads and compares, it never writes), and `.mergify.yml` names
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

  **The patch arm asks ONE question: is the change this PR AUTHORED still the change a
  reviewer approved?** Since #14926 (owner ruling 2026-11-30) it does NOT require a base
  advance: a **rebase**, a **force-push** and a **later push** are all carry-eligible, and
  what accepts or refuses is the projection comparison. It never was a commit-identity
  bound on the BINDING arm — see the #2982 note below — and the same reasoning was applied
  to this arm after PR #14892 was reviewed CLEAN at `33f54ce`, pushed twice more (`f3ddb62`,
  `05e7da9`) and charged three 20–40 minute reviews in one hour. The producer half had
  already stopped charging for it: agent-infra's `record-review.sh`
  `patch_dimension_carry` (#1377) carries a rebase with no ancestry read, and the local
  rail carries on it — the server gate was the last half still refusing.

  What the arm still checks, all fail-closed:

  1. **The ANCHOR.** The reviewed side is fetched as
     `compare/<current base>...<the marker's signed @ sha>` and must normalize to the
     marker's own signed `diff=` before a single changed line is compared. A mismatch is
     a refusal — never a guess about bytes of unknown provenance.
  2. **The projection.** This PR's live patch projection must equal the reviewed one,
     byte-exact (see the residual list for what a projection cannot see).
  3. **If the graph cannot be read** (API failure, a page that lists fewer commits
     than it claims, a count that does not match the number of SHAs actually
     rendered, or an answer of a different SHAPE — absent or non-numeric counts, a
     status outside `ahead`/`behind`/`diverged`/`identical`), the arm refuses and the
     log says the read FAILED and to re-run — it does not guess.
     ⛔ The SHAPE and ARITY halves are checked **before** the answer is interpreted:
     the counts used to default to `0`, so a differently-shaped answer read as a
     consistent page (`0 == 0`) and skipped the branch-side read and the history loop
     entirely. `presence, then arity, then meaning` is what closes that — the reviewed
     and branch-side SHA lists must each render exactly as many entries as their count
     claims, so `0` always means an EMPTY list rather than a list that was never
     rendered. A page that says `ahead`/`diverged` with ZERO commits between two
     different shas is SELF-CONTRADICTORY (GitHub cannot render it) and is refused for
     that reason too; the guard is scoped to those two statuses, because `behind` — a
     force-push back to an earlier state — legitimately renders an EMPTY page (pinned by
     `(t32i)`); and an unrecognised status is reported as an UNREADABLE graph, not as a
     rewrite, which would send you to buy a 20–40 minute re-review for an API blip
     (harness cases `(t32a)`–`(t33)`). The workflow header names, guard by guard, which
     row pins it — and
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

  ⛔ **WHAT #14926 REMOVED, AND WHY IT MUST NOT BE RE-ADDED WITHOUT REOPENING IT.** Two
  history preconditions were added by #4255 in response to a real, measured false pass and
  were removed by owner ruling:

  - **Ancestry** — the reviewed commit had to be reachable from the head. Required because
    a bare force-push could keep the reviewed `+`/`-` lines and MOVE them inside one scope.
    It also refused the repo's own documented refresh path, `git rebase origin/main`.
  - **Merge-commits-only** — every commit gained after the review had to be a merge commit.
    Required because an ordinary commit could relocate the same lines inside one scope.

  Both are now INFORMATIONAL: they set a flag the log prints as a `::notice::` when nothing
  carried, so the operator can see what the history looked like — but they no longer refuse.
  The history reads themselves stay, because an unreadable or truncated page is still a
  fail-closed refusal. Harness `(t22)` and `(t23)` pin EACH removal in both directions
  (a rewrite / authored commit with a matching patch carries; the same shape with one
  edited authored byte refuses) and each carries a mutation that restores the `return 1`
  and asserts the refusal comes back. `(t20b)` pins the residual this re-opens, in the
  direction that must hold: it CARRIES.

  ⛔ **The patch arm cannot mint evidence.** It is consulted only after the
  marker's own signed `diff=` has been REPRODUCED by the gate: it fetches
  `compare/<current base>...<the marker's signed @ sha>`, normalizes those bytes,
  and requires the result to equal the marker's `diff=` (the **anchor**). A
  patch match with a wrong anchor is a refusal. Nothing here relaxes the
  sha-match or the diff-match arm, and the green path pays no extra API call.

  **What the patch arm does NOT do.** Its residual is narrower than "position
  blind" but it is not zero, and it is declared rather than hidden:

  - **A relocation into a scope whose heading TEXT is unchanged** (a second function whose
    signature text is identical, two identical letter-initial lines above two different
    hunks, two letter-initial lines in a driverless text file) still projects identically
    — the frame is a STRING, not a position, and every context line between the old and new
    position is dropped. ⛔ A `## markdown heading` is NOT one of these: git derives the
    funcname from the last preceding line matching `^[A-Za-z_$]` (see the over-block bullet
    below), so a `##` line can never be a frame and duplicate markdown headings do not by
    themselves create one — measured: across 2,307 hunk headers touching `docs/*.md`, ZERO
    begin with `#`. It cannot approve a new, edited, deleted or renamed line; it can carry
    a relocation of already-reviewed lines WITHIN a scope **or BETWEEN two scopes whose
    heading text is equal**. ⛔ Meaured and pinned from both sides: one hunk per side at DIFFERENT line
    ranges with the SAME heading text projects identically and carries end to end
    (`(t20e)`), while the same move into a differently-NAMED scope refuses (`(t20)`).
    ⛔ The boundary is the heading TEXT, not the hunk — an earlier revision of this bullet
    narrowed it to "within one hunk" on the strength of a fixture that put TWO hunks in
    ONE diff (a reordering, which refuses); a real relocation renders one hunk per side
    and CARRIES, which is what the bullet above originally said. Do not re-narrow this
    without re-measuring that shape. ⛔ **"Unchanged change" does NOT mean "no authored
    lines moved".** The projection keeps every `+`/`-` line of the WHOLE PR diff
    byte-exact, so a commit that ADDS one — including a comment line, or a reformat that
    produces its own hunk — is a change and refuses. The shapes that carry are the
    ZERO-NET-DIFF ones: a rebase, a force-push, a merge-forward, an empty commit, a
    message-only edit. ⛔ **THIS BULLET IS WIDER SINCE #14926**: #4255 bounded
    it with the ancestry and merge-commits-only preconditions, so a rewrite or a later
    push refused; with those removed it now reaches a **rebase** and a **later push** as
    well as a merge-forward whose conflict resolution moved the author's own lines.
    `(t20b)` asserts that it DOES carry rather than claiming it does not, and pins the
    counter-direction (one edited authored byte on the same pair still refuses); `(t20e)`
    pins the shape the docs describe — one hunk on each side at DIFFERENT line ranges with
    the SAME heading text carries end to end on a rewritten branch — plus its
    counter-direction (the same line under a DIFFERENTLY-NAMED scope refuses).
  - **A relocation whose hunk LINE NUMBERS are the only thing that moved** is carried
    by **rule (b)**, not by this arm — the normalized binding digest drops hunk
    numbers by design (#1362), so such a pair is diff-identical and rule (c) is never
    consulted. That is a pre-existing property of the binding normalizer, unchanged
    here, and it is NOT bounded by any rule-(c) guard. `(t20b)` deliberately MOVES the
    authored line across context lines, so the binding digest moves with it and the row
    tests rule (c) rather than passing through this path (a first version of it kept the
    line in place and differed only in hunk numbers, so it stayed green with the patch
    arm disabled — measured; a second kept it in place and differed in a context line,
    which proved the projection drops context but constructed no relocation).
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
⛔ This is not advice for the BINDING arm alone. The PATCH arm carried the same bound
between #4255 and #14926 — ancestry plus merge-commits-only — and it re-created the
deadlock inside the one arm whose whole job is to answer "did the AUTHORED change move?".
The owner's 2026-11-30 ruling on #14926 removed both. A future reader who finds a carry
refused must not reinstate them; reopen #14926 in its own home instead.

### Tests

The gate's shell logic runs inline in the workflow step (the job carries an
`actions/checkout` of the DEFAULT-branch revision and an `Ensure gh` step —
`bash .github/scripts/runner-tools.sh ensure gh`, the #9018 runner tool
contract that closed #9942 — so the script is in the workspace, but the gate
logic itself is still inline rather than a repo script), so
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
moves after a record **because of new review-fix commits that changed something a
reviewer approved**, re-run the code-review skill and re-record at the new head.
If it moves only because the branch was updated against `main` — whether by a merge
commit or by a rebase plus `--force-with-lease` — the three-dot diff is unchanged and
the recorded evidence remains valid **for this check**. ⛔ And if the head moved but the
**authored change** did not — a rebase, a force-push, a later commit whose NET effect on
the PR's diff is zero (an empty commit, a message-only edit) — the patch arm carries the
record since #14926 and **no re-record and no fresh review is owed**; do not re-record one
"to be safe", that is the tax the ruling removed. ⛔ **"It touched no line the reviewer
saw" is NOT one of those shapes.** The projection keeps every `+`/`-` line of the WHOLE
PR diff byte-exact, so a later commit that edits a line outside the reviewed hunk is still
a change, and it refuses — correctly.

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
| `is stale` | marker is for another head sha, and its `diff=` is absent, could not be hashed live, matches neither the normalized nor the raw digest, AND its patch projection does not match this PR's — or one of rule (c)'s FAIL-CLOSED reads refused. Check the run log for `passed via PATCH match`: if that line is present the gate DID carry, and the red you are reading is from a different job | re-run the review and re-record at the new head. ⛔ Before treating a red here as a gate bug, read the log for what rule (c) emitted. **Three of the five are ACTIONABLE refusals or read failures**: **`the ANCHOR held`** — the reviewed bytes were reproduced but the authored change still differs, which is either new content (a fresh review IS owed) or the declared OVER-BLOCK where a base advance rewrote the hunk's enclosing-scope heading; **`could not READ this PR's commit graph`** — a FAIL-CLOSED refusal, not evidence the review is stale: **re-run the job first**, the carry may still apply; and the PROBE CAP — `stopped after N distinct SIGNED patch probes`, which can cost the carry on a PR with many recorded reviews. **The other two are NOTES and are never the reason** (since #14926 they do not refuse anything): **`is NOT an ancestor of this PR's head`** — the branch was force-pushed/rebased/amended, and **`gained a NON-MERGE commit after the reviewed sha`** — a later push. Both are now ACCEPTABLE on their own; if either is printed beside `the ANCHOR held`, the projection is what refused. ⛔ If NONE of them is present, **re-run the job first**: several failure arms are SILENT and fail-closed by design — the base-sha read (`p_base` not 40-hex), the reviewed-diff `compare` fetch (failed, empty, or no `diff --git`), an ANCHOR mismatch, and an empty projection all refuse without a warning, and a marker minted with the producer's legacy **raw** digest lands here too (refused by design, see the residual list above). Only a RE-RUN that still refuses, with nothing you authored changed, is a bug in this gate — not a missing review |
| `NO marker in this PR's body[ or its admitted comments] is bound to <head>` | the stale verdict, stated as what it examined: `or its admitted comments` appears only when the comment channel was actually read. It prints `candidate marker(s): N` (with their shas), the channel the last candidate came from, the head it expected, and the provenance of BOTH sources (`body=<rest-live\|event-snapshot>`, `comments=<read\|NOT-READ>`) | if `body=event-snapshot` the run judged a body frozen at the event, so re-run the check before acting — a record posted afterwards is invisible to it; if `comments=NOT-READ` the comment side was never examined; otherwise re-record at the head |
| `the LIVE body could not be used (…)` | the run fell back to the event payload: the REST read failed, or it succeeded and returned an empty body | re-run the check before acting on the verdict; the evidence may still be valid |
| `live diff hash could not be computed` | the REST diff fetch failed; a `diff=` marker fails closed rather than carrying forward | re-run the job once the API is reachable — the evidence may still be valid |
| `carries no well-formed 40-hex recorded sha` | marker's `@` field is not a full sha | re-record with a full 40-char head sha |
| `malformed marker` | signed, but the line shape drifted from what this gate accepts | update the gate/producer together |

## After the merge: the attestation audit (#11983)

`ai-review-gate` is a required context, but the required-check system does not bind the
identity that performs a merge when administrator enforcement is off and the ruleset names
that identity as a bypass actor — so a merge can land at a head where the gate was absent,
queued, or already settled red (#11904, #12048, #12106, #15666). The prevention belongs in
the merge path (tracked on #11983); the half this repo can carry is the disclosure, and it
is mechanical:

`.github/workflows/merge-attestation-audit.yml` runs on every push to `main` (and on
`workflow_dispatch` with a PR number), resolves the merged PR, and reads the
`ai-review-gate` check-runs on the **merged head** (`filter=all`, newest attempt per check
by `id`). It answers one question — was a completed `ai-review-gate` success the live
attempt at or before `merged_at`? The decision and the comment text live in
`.github/scripts/merge-attestation-audit.js` (covered by
`tests/test_merge_attestation_audit.py`).

- **Attested** → a notice, no comment, green run.
- **Not attested** → one idempotent comment on the merged PR (keyed
  `<!-- merge-attestation-gap:<merged head sha> -->`) naming the merged head, the merge
  commit, the gate state at the merge, the newest attempt on that head, and the newest head
  the PR's `review recorded:` marker bound — plus a failed `audit` run. The comment records
  the disposition; it does not block or reverse the merge.
- **Unreadable** (API error) → a warning and a green run. The audit never accuses from a
  read that failed.

The audit does not re-implement the gate's marker verification: a second copy of that
predicate would drift from the gate, and the gate's own check-run already answers whether
the merged head carried valid evidence at that moment.
