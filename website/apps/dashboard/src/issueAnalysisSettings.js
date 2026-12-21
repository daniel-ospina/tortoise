// #1843 Slice 2b: org-level GitHub issue impact-analysis settings.
//
// Pure (no React, no DOM), so `node --test` unit-tests it directly. It owns
// hydration from GET /v1/onboarding/state, strict validation/clamping, wire
// serialization for PATCH /v1/onboarding/state, the local lookback-choice
// derivation, and the honest job-counter summary rendered beside sync counts.

export const ISSUE_ANALYSIS_DEFAULT_ENABLED = true
export const ISSUE_ANALYSIS_DEFAULT_WINDOW_MODE = 'days'
export const ISSUE_ANALYSIS_DEFAULT_WINDOW_DAYS = 90
export const ISSUE_ANALYSIS_MIN_WINDOW_DAYS = 1
export const ISSUE_ANALYSIS_MAX_WINDOW_DAYS = 3650
export const ISSUE_ANALYSIS_WINDOW_MODES = Object.freeze(['days', 'lifetime'])

export const ISSUE_ANALYSIS_WINDOW_CHOICES = Object.freeze({
  DAYS_90: 'days90',
  CUSTOM: 'custom',
  LIFETIME: 'lifetime',
})

export const ISSUE_ANALYSIS_DEFAULT_SETTINGS = Object.freeze({
  enabled: ISSUE_ANALYSIS_DEFAULT_ENABLED,
  windowMode: ISSUE_ANALYSIS_DEFAULT_WINDOW_MODE,
  windowDays: ISSUE_ANALYSIS_DEFAULT_WINDOW_DAYS,
})

// Strict integer clamp for the numeric wire field: non-integers (strings,
// floats, booleans, NaN) are refused, integers outside 1..3650 are clamped.
export function clampWindowDays(value) {
  if (typeof value !== 'number' || !Number.isFinite(value) || !Number.isInteger(value)) return null
  return Math.min(ISSUE_ANALYSIS_MAX_WINDOW_DAYS, Math.max(ISSUE_ANALYSIS_MIN_WINDOW_DAYS, value))
}

// Strict parser for the custom-days input. Accepts an integer number or a
// signed integer string, clamps to 1..3650, and returns null for anything else
// (empty, decimal, non-numeric) so callers can leave the last valid value.
export function parseWindowDaysInput(raw) {
  if (typeof raw === 'number') return clampWindowDays(raw)
  if (typeof raw !== 'string') return null
  const trimmed = raw.trim()
  if (!/^[+-]?\d+$/.test(trimmed)) return null
  const parsed = Number(trimmed)
  if (!Number.isSafeInteger(parsed)) return null
  return Math.min(ISSUE_ANALYSIS_MAX_WINDOW_DAYS, Math.max(ISSUE_ANALYSIS_MIN_WINDOW_DAYS, parsed))
}

function normalizeEnabled(raw) {
  return typeof raw === 'boolean' ? raw : ISSUE_ANALYSIS_DEFAULT_ENABLED
}

function normalizeWindowMode(raw) {
  return ISSUE_ANALYSIS_WINDOW_MODES.includes(raw) ? raw : ISSUE_ANALYSIS_DEFAULT_WINDOW_MODE
}

function normalizeWindowDays(raw) {
  const clamped = clampWindowDays(raw)
  return clamped == null ? ISSUE_ANALYSIS_DEFAULT_WINDOW_DAYS : clamped
}

// Accepts either the internal shape ({enabled, windowMode, windowDays}) or the
// wire shape ({github_issues_analysis_*}). Absence keeps the server's defaults
// (enabled true, days, 90); malformed values fall back to those defaults.
export function normalizeIssueAnalysisSettings(raw) {
  const src = raw && typeof raw === 'object' ? raw : {}
  const has = (key) => Object.prototype.hasOwnProperty.call(src, key)
  const enabledRaw = has('github_issues_analysis_enabled')
    ? src.github_issues_analysis_enabled
    : src.enabled
  const modeRaw = has('github_issues_analysis_window_mode')
    ? src.github_issues_analysis_window_mode
    : src.windowMode
  const daysRaw = has('github_issues_analysis_window_days')
    ? src.github_issues_analysis_window_days
    : src.windowDays
  return {
    enabled: normalizeEnabled(enabledRaw),
    windowMode: normalizeWindowMode(modeRaw),
    windowDays: normalizeWindowDays(daysRaw),
  }
}

// Mirrors the backend's Slice 2a sanitizer: an out-of-range stored days value
// falls back to the default 90 (the analyzer's actual value), not a clamped
// boundary, so the dashboard never displays a value the analyzer is not using.
function hydrateWindowDays(raw) {
  if (typeof raw !== 'number' || !Number.isInteger(raw)
      || raw < ISSUE_ANALYSIS_MIN_WINDOW_DAYS || raw > ISSUE_ANALYSIS_MAX_WINDOW_DAYS) {
    return ISSUE_ANALYSIS_DEFAULT_WINDOW_DAYS
  }
  return raw
}

export function hydrateIssueAnalysisSettings(onboarding) {
  const src = onboarding && typeof onboarding === 'object' ? onboarding : {}
  const has = (key) => Object.prototype.hasOwnProperty.call(src, key)
  const enabledRaw = has('github_issues_analysis_enabled')
    ? src.github_issues_analysis_enabled
    : src.enabled
  const modeRaw = has('github_issues_analysis_window_mode')
    ? src.github_issues_analysis_window_mode
    : src.windowMode
  const daysRaw = has('github_issues_analysis_window_days')
    ? src.github_issues_analysis_window_days
    : src.windowDays
  return {
    enabled: normalizeEnabled(enabledRaw),
    windowMode: normalizeWindowMode(modeRaw),
    windowDays: hydrateWindowDays(daysRaw),
  }
}

// Applies only the fields the user changed before hydration over the
// server-seeded values, so a pre-hydration touch never overwrites untouched
// stored fields with local defaults.
export function mergeIssueAnalysisWithHydrated(local, hydrated, dirtyFields) {
  const base = normalizeIssueAnalysisSettings(hydrated)
  const localNormalized = normalizeIssueAnalysisSettings(local)
  const dirty = dirtyFields || {}
  const isDirty = (key) => (typeof dirty.has === 'function'
    ? dirty.has(key)
    : (Array.isArray(dirty) ? dirty.includes(key) : !!dirty[key]))
  return {
    enabled: isDirty('enabled') ? localNormalized.enabled : base.enabled,
    windowMode: isDirty('windowMode') ? localNormalized.windowMode : base.windowMode,
    windowDays: isDirty('windowDays') ? localNormalized.windowDays : base.windowDays,
  }
}

export function serializeIssueAnalysisSettings(settings) {
  const normalized = normalizeIssueAnalysisSettings(settings)
  return {
    github_issues_analysis_enabled: normalized.enabled,
    github_issues_analysis_window_mode: normalized.windowMode,
    github_issues_analysis_window_days: normalized.windowDays,
  }
}

// The UI's three-way lookback choice. "Last 90 days" and "Custom days" share
// the wire mode "days"; the distinction is local so selecting Custom while the
// value is still 90 does not snap the control back to the default option.
export function windowChoiceFor(settings) {
  const normalized = normalizeIssueAnalysisSettings(settings)
  if (normalized.windowMode === 'lifetime') return ISSUE_ANALYSIS_WINDOW_CHOICES.LIFETIME
  return normalized.windowDays === ISSUE_ANALYSIS_DEFAULT_WINDOW_DAYS
    ? ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90
    : ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM
}

// Keeps an explicit "Custom days" selection when the settings are a day-mode
// window (windowChoiceFor alone would snap days == 90 back to the 90-day
// preset), e.g. after hydration or when a failed PATCH reverts the value.
export function choicePreservingCustom(settings, currentChoice) {
  const normalized = normalizeIssueAnalysisSettings(settings)
  if (normalized.windowMode === 'days'
      && currentChoice === ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM) {
    return ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM
  }
  return windowChoiceFor(normalized)
}

// Returns the next internal settings for a choice, or null when a custom-days
// value is invalid (the caller keeps the current value and shows no update).
export function applyWindowChoice(settings, choice, rawCustomDays) {
  const normalized = normalizeIssueAnalysisSettings(settings)
  if (choice === ISSUE_ANALYSIS_WINDOW_CHOICES.LIFETIME) {
    return { ...normalized, windowMode: 'lifetime' }
  }
  if (choice === ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM) {
    const days = rawCustomDays == null ? normalized.windowDays : parseWindowDaysInput(rawCustomDays)
    if (days == null) return null
    return { ...normalized, windowMode: 'days', windowDays: days }
  }
  if (choice === ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90) {
    return { ...normalized, windowMode: 'days', windowDays: ISSUE_ANALYSIS_DEFAULT_WINDOW_DAYS }
  }
  return normalized
}

function positiveInt(value) {
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : 0
}

function formatCount(value) {
  return String(value).replace(/\B(?=(\d{3})+(?!\d))/g, ',')
}

// Honest analysis counters: zero and absent fields are omitted, never rendered
// as "0 analyzed". Singular/plural tracked so the line reads naturally.
export function jobAnalysisSummary(job) {
  if (!job || typeof job !== 'object') return []
  const parts = []
  const analyzed = positiveInt(job.issues_analyzed)
  if (analyzed > 0) parts.push(`${analyzed} ${analyzed === 1 ? 'issue' : 'issues'} analyzed`)
  const tokens = positiveInt(job.analysis_tokens_used)
  if (tokens > 0) parts.push(`${formatCount(tokens)} Ingest ${tokens === 1 ? 'token' : 'tokens'} used`)
  const pending = positiveInt(job.issues_pending_budget)
  if (pending > 0) parts.push(`${pending} ${pending === 1 ? 'issue' : 'issues'} pending Ingest token budget`)
  return parts
}

export function jobAnalysisSummaryLine(job) {
  return jobAnalysisSummary(job).join(' · ')
}
