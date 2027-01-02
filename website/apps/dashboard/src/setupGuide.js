// Completion is a server observation. Legacy steps can describe setup, but
// first-points-filed also used to be set by the identity seed.
export const SETUP_GUIDE_COUNTED = Object.freeze(['first-use-observed'])

export function setupGuide(state) {
  // state: the merged onboarding projection (jsonb + FLOW keys).
  const empty = {
    rows: [], done: 0, total: 0, percent: 0, currentStep: null,
    status: 'active', collapsed: false, degraded: false,
  }
  if (!state) return { ...empty, status: 'loading' }

  // DEGRADED: the server could not read the graph — FLOW markers are the
  // literal 'unavailable' string (never a fabricated default checklist).
  if (state.status === 'unavailable' || state.fork === 'unavailable'
      || state.version === 'unavailable' || state.compact === 'unavailable') {
    return { ...empty, status: 'unavailable', degraded: true }
  }

  const done = Array.isArray(state.completed_steps) ? state.completed_steps : []
  const rows = [
    { id: 'first-use-observed', label: 'Save a memory or session, record a decision, confirm a map change or connect an integration' },
    { id: 'harness-connected', label: 'Agent connected' },
    { id: 'capture-disclosed', label: 'Capture disclosure' },
  ].map((row) => ({
    ...row,
    counted: SETUP_GUIDE_COUNTED.includes(row.id),
    done: done.includes(row.id),
  }))
  const counted = rows.filter((r) => r.counted)
  const completedCounted = counted.filter((r) => r.done).length

  return {
    rows,
    done: completedCounted,
    total: counted.length,
    percent: counted.length ? Math.round((completedCounted / counted.length) * 100) : 0,
    currentStep: (counted.find((r) => !r.done) || {}).id || null,
    // collapse on WIRE completion too: a grandfathered org completed via the
    // legacy wizard (jsonb onboarding_complete=true, node absent) serves
    // status 'active' but must never render a false active checklist.
    status: state.status === 'complete' || state.onboarding_complete === true ? 'complete' : 'active',
    collapsed: state.status === 'complete' || state.onboarding_complete === true,
    degraded: false,
  }
}
