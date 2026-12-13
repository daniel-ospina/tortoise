// memorySourcesStatus.js — #1894: indexed-state + job-progress derivations
// for the memory-source panel. Pure (no React), node --test unit-tested
// (mirrors sessionKey.js / captureStatus.js — zero deps).

// ISO/epoch → relative "N min ago" (or a short date for stale times).
// Missing/unknown → null (the caller omits the suffix — never fabricates).
export function formatRelativeTime(isoAt, nowMs) {
  if (!isoAt) return null
  const t = Date.parse(isoAt)
  if (Number.isNaN(t) || !nowMs) return null
  const secs = Math.max(0, Math.floor((nowMs - t) / 1000))
  if (secs < 60) return 'just now'
  if (secs < 3600) return `${Math.floor(secs / 60)} min ago`
  if (secs < 86400) return `${Math.floor(secs / 3600)} hr ago`
  return new Date(t).toLocaleDateString()
}

// ── #1924: source-switch derivations ─────────────────────────────────
// A memory-source switch is ON when its persisted ENABLE flag is not
// explicitly false AND the source's own on-fact holds (an unsaved wantOn
// counts too — that is the not-yet-connected / not-yet-indexed path where the
// row reveals its Connect / Index action instead of running a job).
//
// The ENABLE flag is INDEPENDENT of github_connected: before #1924 the Issues
// off-toggle wrote github_connected=false, so hiding issues also disconnected
// the connection (killing the docs source and forcing a fresh OAuth to
// re-enable). Absent/undefined is treated as ON, so state written before these
// keys existed keeps the pre-#1924 behavior.
function sourceSwitchOn(enabledFlag, onFact, wantOn) {
  if (enabledFlag === false) return false
  return !!wantOn || !!onFact
}

// Issues: the on-fact is the GitHub CONNECTION (issues need a token).
export function issuesSourceOn(state, wantOn) {
  return sourceSwitchOn(
    state && state.issues_enabled,
    !!(state && state.github_connected),
    wantOn,
  )
}

// Docs: the on-fact is the INDEXED record — docs stay on across reloads once
// indexed, and the off-toggle is what the pre-#1924 switch lacked.
export function docsSourceOn(state, wantOn) {
  return sourceSwitchOn(
    state && state.docs_enabled,
    !!(state && state.github_docs_indexed),
    wantOn,
  )
}

// Docs synced label: "Last synced" always (truthful ON-state), with the
// relative-time suffix ONLY when a persisted timestamp exists (legacy
// indexed teams have no timestamp — honest omission, no fabricated time).
// Deliberately does NOT depend on githubConnected — the label is a
// historical claim about indexing, not current connectivity.
// SEMANTICS (parity with the github_docs_indexed bool): the timestamp is
// stamped whenever indexing "made progress" (>=1 repo processed) — incl.
// quota-partial / mid-walk-error runs that the job card shows as failed.
// The label reads "Last synced · just now" beside a failed card on purpose:
// content WAS indexed before the run errored (resumable-cursor behavior,
// same claim the bool already made pre-#1894). The job card is the
// failure surface; this label is the progress surface.
export function docsIndexedLabel(state, nowMs) {
  if (!state || !state.github_docs_indexed) return null
  const rel = formatRelativeTime(state.github_docs_indexed_at, nowMs)
  return rel ? `Last synced · ${rel}` : 'Synced'
}

// Elapsed seconds from the job dict (epoch started_at/created_at — the
// _INDEX_JOBS mint uses time.time()). Missing timestamps (client-minted
// {status:'starting'} pre-POST job) → null.
export function jobElapsedSecs(job, nowMs) {
  if (!job || !nowMs) return null
  const t = job.started_at != null ? job.started_at
         : job.created_at != null ? job.created_at : null
  if (t == null) return null
  return Math.max(0, Math.floor(nowMs / 1000 - t))
}

export function fmtElapsed(secs) {
  if (secs == null) return null
  const m = Math.floor(secs / 60)
  const s = secs % 60
  return m > 0 ? `${m}m ${s}s` : `${s}s`
}

// Live job-status line: elapsed ALWAYS; progress + ETA only when real
// fields exist (never fabricated — ETA suppressed at progress 0 or >=100,
// matching the github first-run ONE-repo bound and the nngroup/codemia
// guidance on honest progress). The repos count renders whenever both
// fields exist; only the ETA/% is progress-gated.
export function jobStatusLine(job, nowMs) {
  if (!job) return null
  const elapsed = fmtElapsed(jobElapsedSecs(job, nowMs))
  const parts = []
  if (elapsed) parts.push(elapsed)
  const processed = job.repos_processed
  const total = job.repos_total
  // Repos count only when the total is MEANINGFUL: the docs job is
  // pre-seeded with repos_processed=0/repos_total=0, so the pre-first-write
  // window would render a fabricated-looking "0/0 repos" (the github job
  // mints with NO repos fields — elapsed-only there; total===0 mirrors
  // that absent-fields path).
  if (processed != null && total != null && total > 0) {
    parts.push(`${processed}/${total} repos`)
    if (job.progress != null && job.progress > 0 && job.progress < 100) {
      const remain = 100 - job.progress
      const secs = jobElapsedSecs(job, nowMs)
      if (secs != null && secs > 5) {
        const eta = Math.round((secs / job.progress) * remain)
        // ETA floor: a per-repo rate extrapolation with a tiny remainder
        // (progress 99 + one slow tail repo) reads "~0s/~3s left" while
        // the walk runs on — fake precision. Suppress any ETA < 5s so the
        // line degrades to elapsed + "N/M repos" (never a false countdown).
        if (eta >= 5) parts.push(`~${fmtElapsed(eta)} left`)
      }
    }
  }
  // No repos fields (or total 0) → elapsed only. A bare % is never
  // rendered: backend writes progress + repos_processed + repos_total
  // TOGETHER (live `_job` writes), so progress-without-repos never occurs
  // and rendering a bare percentage would be a half-truth.
  return parts.length ? parts.join(' · ') : null
}
