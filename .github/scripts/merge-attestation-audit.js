#!/usr/bin/env node
'use strict';

/**
 * merge-attestation-audit.js — the post-merge half of #11983.
 *
 * WHAT #11983 MEASURES. A merge lands at a head that no review evidence covered: the required
 * `ai-review-gate` context is bypassable by the identity that performs the merge
 * (`enforce_admins: false` + the ruleset bypass actor), so a head can merge while the gate has
 * not posted, is queued, or has already settled red. The merge itself is not something a repo
 * file can prevent (the enforcement has to live in the merge path — see the issue), and the
 * only half a lane can land is the DISCLOSURE half, mechanical: when a merge lands at a head
 * whose gate was not green at the moment of the merge, say so ON THE PR, naming which head the
 * newest `review recorded:` marker bound and which head merged. Without it, a reader sees a red
 * gate plus a record line naming a different head and cannot tell a benign late review from a
 * P1 shipping (measured consequence on #11904 -> #11958, #12106 -> #12153, #15666).
 *
 * WHAT IT READS. One source of truth for "was the merged head attested": the `ai-review-gate`
 * check-runs that GitHub recorded ON THE MERGED PR HEAD, newest attempt per check, `filter=all`
 * (the API default is `latest`, which hides the attempts). This module does NOT re-implement
 * the gate's marker verification (signing, diff/patch binding) — a second copy of that predicate
 * would drift from the gate, and the gate already answers it as a check-run.
 *
 * THE ONE QUESTION IT ANSWERS. Did a COMPLETED `ai-review-gate` success cover the merged head
 * at or before `merged_at`? Attempts are ordered by check-run `id` (the fleet's recorded rule:
 * newest attempt per check by `id`, never a status rollup — a re-run adds attempts, it does not
 * clear them). A newer attempt that had started at/before the merge and had NOT completed (or a
 * queued attempt whose timestamps are both null, which cannot be placed in time) means the
 * check's live state at the merge instant was not a completed success -> NOT attested.
 *
 * This module is a pure predicate + text builder (plain CJS, no dependencies, repo convention)
 * so the contract is unit-tested by `tests/test_merge_attestation_audit.py` instead of living
 * untestable inside a github-script block. It never writes to GitHub itself; the workflow does.
 *
 * CLI dry-run modes (all print JSON):
 *   node merge-attestation-audit.js resolve-pr '<commit message>'
 *   node merge-attestation-audit.js decide '<merged_at ISO>' '<check-runs JSON array>'
 *   node merge-attestation-audit.js marker '<pr body>' '<comments JSON array>'
 *   node merge-attestation-audit.js body '<audit input JSON>'
 */

const GATE_CHECK_NAME = 'ai-review-gate';

// A squash-merge subject in this repo ends with `(#12345)`; a merge-commit subject is
// `Merge pull request #12345 from ...`.
const SQUASH_PR_RE = /\(#(\d+)\)\s*$/;
const MERGE_PR_RE = /^Merge pull request #(\d+)\b/;

// Signed marker carrier shape (producer: record-review.sh): `review recorded: reviews/<PR>.json
// verdict=<v> @ <40-hex> ...`. Only the head sha is read here, as an INFORMATIONAL datum — the
// HMAC check stays the gate's.
const MARKER_RE = /review recorded:[^\n]*?@\s*([0-9a-fA-F]{40})/g;

function parseMs(iso) {
  if (typeof iso !== 'string' || iso === '') return null;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? ms : null;
}

/**
 * The merged PR number implied by a commit subject, or null.
 *
 * NOT a substitute for the association API — the workflow resolves the PR from the commit first
 * and only uses this as a fallback (some merges are rebase merges, whose `merge_commit_sha` is
 * null). A message with no `(#N)` / `Merge pull request #N` subject is a direct push -> null.
 */
function resolvePrNumber(message) {
  if (typeof message !== 'string' || message === '') return null;
  const subject = message.split('\n', 1)[0].trim();
  const merge = MERGE_PR_RE.exec(subject);
  if (merge) return parseInt(merge[1], 10);
  const squash = SQUASH_PR_RE.exec(subject);
  if (squash) return parseInt(squash[1], 10);
  return null;
}

function gateAttempts(runs) {
  if (!Array.isArray(runs)) return [];
  return runs
    .filter((r) => r && r.name === GATE_CHECK_NAME)
    .slice()
    .sort((a, b) => (Number(a.id) || 0) - (Number(b.id) || 0));
}

function summarize(run) {
  if (!run) return null;
  return {
    id: run.id === undefined ? null : run.id,
    status: run.status || null,
    conclusion: run.conclusion || null,
    started_at: run.started_at || null,
    completed_at: run.completed_at || null,
  };
}

/**
 * Decide whether the merged head was attested at the merge instant.
 *
 * @param {Array<object>} runs  every check-run on the merged PR head (`filter=all`)
 * @param {string} mergedAt     the PR's `merged_at` ISO timestamp
 * @returns {{attested: boolean, state: string, attempts: number,
 *            live_at_merge: object|null, newest: object|null, unplaceable_newer: boolean}}
 */
function decide(runs, mergedAt) {
  const mergedMs = parseMs(mergedAt);
  const attempts = gateAttempts(runs);
  const newest = summarize(attempts[attempts.length - 1] || null);
  if (mergedMs === null) {
    // No merge timestamp -> cannot place the attempts in time. Never claim attested.
    return {
      attested: false,
      state: 'unplaceable',
      attempts: attempts.length,
      live_at_merge: null,
      newest,
      unplaceable_newer: false,
    };
  }
  // An attempt is "live at the merge" when it had started — or completed — at or before
  // `merged_at`. Ordered by id (ascending in `attempts`), the last one is the check's state at
  // the moment the merge decision was taken.
  const placed = attempts.filter((r) => {
    const s = parseMs(r.started_at);
    const c = parseMs(r.completed_at);
    return (s !== null && s <= mergedMs) || (c !== null && c <= mergedMs);
  });
  const liveAtMerge = placed[placed.length - 1] || null;
  const liveId = liveAtMerge ? Number(liveAtMerge.id) || 0 : -1;
  // A queued attempt carries null `started_at` AND `completed_at`, so it cannot be placed in
  // time. One newer than the live attempt still means the latest status is unknown, so the
  // safe direction is NOT attested.
  const unplaceableNewer = attempts.some((r) => {
    const s = parseMs(r.started_at);
    const c = parseMs(r.completed_at);
    return s === null && c === null && (Number(r.id) || 0) > liveId;
  });
  // A run that STARTED before the merge and only completed AFTER it reads back, in a post-merge
  // query, as `status: completed` — so the completion timestamp is load-bearing: a gate that was
  // still in flight when the merge landed was NOT green at the merge (the #12106 / #15065 shape).
  const liveCompletedMs = liveAtMerge ? parseMs(liveAtMerge.completed_at) : null;
  const liveCompletedByMerge = liveCompletedMs !== null && liveCompletedMs <= mergedMs;
  const liveIsSuccess =
    liveAtMerge !== null && liveAtMerge.status === 'completed' && liveAtMerge.conclusion === 'success';
  const attested = liveIsSuccess && liveCompletedByMerge && !unplaceableNewer;

  let state;
  if (attested) {
    state = 'attested';
  } else if (unplaceableNewer) {
    state = liveIsSuccess ? 'success-withheld-unplaceable-newer' : 'withheld-unplaceable-newer';
  } else if (liveAtMerge && liveAtMerge.status === 'completed' && liveCompletedByMerge) {
    state = 'completed-' + (liveAtMerge.conclusion || 'unknown');
  } else if (attempts.length === 0) {
    state = 'absent';
  } else if (liveAtMerge === null) {
    state = 'not-started-by-merge';
  } else {
    state = 'not-completed-by-merge';
  }
  return {
    attested,
    state,
    attempts: attempts.length,
    live_at_merge: summarize(liveAtMerge),
    newest,
    unplaceable_newer: unplaceableNewer,
  };
}

/**
 * The newest head a `review recorded:` marker names, over the same two channels the gate
 * unions (the PR body and its comments). Comments are append-only, so they are scanned in
 * chronological order AFTER the body: the newest comment's marker wins over the body's.
 *
 * @param {string} prBody
 * @param {Array<{body?: string, created_at?: string}>} comments
 * @returns {{marker_head: string|null, markers: number}}
 */
function newestMarkerHead(prBody, comments) {
  const heads = [];
  const scan = (text) => {
    if (typeof text !== 'string') return;
    MARKER_RE.lastIndex = 0;
    let m;
    while ((m = MARKER_RE.exec(text)) !== null) heads.push(m[1].toLowerCase());
  };
  scan(prBody);
  const ordered = (Array.isArray(comments) ? comments : [])
    .slice()
    .sort((a, b) => String((a && a.created_at) || '').localeCompare(String((b && b.created_at) || '')));
  for (const c of ordered) scan(c && c.body);
  return {
    marker_head: heads.length ? heads[heads.length - 1] : null,
    markers: heads.length,
  };
}

/** The idempotency key the comment carries so a re-run cannot post a second copy. */
function commentMarker(mergedHeadSha) {
  return `<!-- merge-attestation-gap:${mergedHeadSha} -->`;
}

function describeAttempt(a) {
  if (!a) return 'none';
  const bits = [`id ${a.id}`, a.status || 'unknown'];
  if (a.conclusion) bits.push(a.conclusion);
  if (a.started_at) bits.push(`started ${a.started_at}`);
  if (a.completed_at) bits.push(`completed ${a.completed_at}`);
  return bits.join(' / ');
}

const STATE_SENTENCES = {
  attested: 'The gate was green at the merged head when the merge landed.',
  absent:
    'No `ai-review-gate` attempt exists on the merged head at all — the required check never ran there.',
  'not-started-by-merge':
    'An `ai-review-gate` attempt exists on the merged head but had not started when the merge landed.',
  'not-completed-by-merge':
    'The `ai-review-gate` attempt on the merged head had not completed when the merge landed.',
  'completed-failure':
    'The `ai-review-gate` attempt live at the merge had concluded `failure` — the merge landed over a red required check.',
  'completed-cancelled':
    'The `ai-review-gate` attempt live at the merge had concluded `cancelled` — not a green verdict.',
  'completed-neutral':
    'The `ai-review-gate` attempt live at the merge had concluded `neutral` — not a green verdict.',
  'completed-skipped':
    'The `ai-review-gate` attempt live at the merge had concluded `skipped` — not a green verdict.',
  'success-withheld-unplaceable-newer':
    'The `ai-review-gate` attempt live at the merge had concluded `success`, but a newer queued attempt carries no timestamps and cannot be placed relative to the merge — the verdict is withheld as NOT attested.',
  'withheld-unplaceable-newer':
    'A queued `ai-review-gate` attempt carries no timestamps and cannot be placed relative to the merge — the verdict is withheld as NOT attested.',
  unplaceable: 'The merge timestamp could not be read, so the gate state at the merge is unknown.',
};

/**
 * The disclosure comment posted on the merged PR (#11983).
 *
 * @param {{merged_sha: string, merged_at: string, head_sha: string,
 *          decision: object, marker_head: (string|null), markers: (number|undefined)}} input
 * @returns {string}
 */
function buildCommentBody(input) {
  const { merged_sha, merged_at, head_sha, decision } = input;
  const markerHead = input.marker_head || null;
  const markers = input.markers === undefined ? null : input.markers;
  const state = decision.state;
  const sentence =
    STATE_SENTENCES[state] ||
    (state.startsWith('completed-')
      ? `The \`ai-review-gate\` attempt live at the merge had concluded \`${state.slice('completed-'.length)}\` — not a green verdict.`
      : `The gate state at the merge could not be classified (\`${state}\`).`);
  const markerCell = markerHead
    ? `\`${markerHead}\`${markers === null ? '' : ` (${markers} marker${markers === 1 ? '' : 's'} on the PR)`}`
    : 'none found in the PR body or its comments';
  const lines = [
    commentMarker(head_sha),
    '⚠️ **Merge attestation gap — no completed `ai-review-gate` success covered the head this PR merged at.**',
    '',
    '| fact | value |',
    '|---|---|',
    `| merged head (\`headRefOid\`) | \`${head_sha}\` |`,
    `| merged at | \`${merged_at}\` |`,
    `| merge commit on \`main\` | \`${merged_sha}\` |`,
    `| \`ai-review-gate\` at merge | \`${state}\` (${decision.attempts} attempt${decision.attempts === 1 ? '' : 's'} on that head) |`,
    `| attempt live at merge | ${describeAttempt(decision.live_at_merge)} |`,
    `| newest attempt on that head | ${describeAttempt(decision.newest)} |`,
    `| newest \`review recorded:\` marker | ${markerCell} |`,
    '',
    sentence,
    '',
    'This is the #11983 class (a merge landing at a head no completed review attestation covered). Nothing here',
    'blocks or reverses the merge — it records the disposition on the PR so a reader does not have to infer it',
    'from a red check.',
  ].filter((l) => l !== null);
  return lines.join('\n') + '\n';
}

// CLI dry-run mode (test contract + manual preview).
if (require.main === module) {
  const [, , mode, a, b] = process.argv;
  let out;
  switch (mode) {
    case 'resolve-pr':
      out = { pr_number: resolvePrNumber(a || '') };
      break;
    case 'decide':
      out = decide(JSON.parse(b || '[]'), a || '');
      break;
    case 'marker':
      out = newestMarkerHead(a || '', JSON.parse(b || '[]'));
      break;
    case 'body': {
      const input = JSON.parse(a || '{}');
      out = { body: buildCommentBody(input), marker: commentMarker(input.head_sha) };
      break;
    }
    default:
      process.stderr.write(
        'usage: merge-attestation-audit.js <resolve-pr|decide|marker|body> [args]\n'
      );
      process.exit(2);
  }
  process.stdout.write(`${JSON.stringify(out, null, 2)}\n`);
}

module.exports = {
  GATE_CHECK_NAME,
  resolvePrNumber,
  decide,
  newestMarkerHead,
  commentMarker,
  buildCommentBody,
};
