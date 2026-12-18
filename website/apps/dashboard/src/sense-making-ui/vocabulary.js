const CANONICAL_PREDICATE_LABELS = {
  measuredBy: 'Measured by',
  hasTarget: 'Success target',
  hasPart: 'Includes',
  contains: 'Includes',
  decomposesInto: 'Decomposes into',
  partOf: 'Part of',
  partOfSprint: 'In sprint',
  addresses: 'Addresses goal',
  dependsOn: 'Depends on',
  gatedBy: 'Gated by',
  consideredIn: 'Option in decision',
  selectedIn: 'Chosen option',
  ownedBy: 'Accountable owner',
  managedBy: 'Managed by',
  assignedTo: 'Assigned to',
  holds: 'Holds stake in',
  serves: 'Provides to',
  realises: 'Implements',
  implements: 'Implements',
  access: 'Accesses',
  produces: 'Produces',
  producedBy: 'Produced by',
  causes: 'Causes',
  transacts: 'Transacts with',
  funds: 'Funds',
  fixes: 'Fixes',
  manifests: 'Manifests',
  blocks: 'Blocks',
  protects: 'Protects',
  belongsTo: 'Belongs to',
  supports: 'Supports',
  refutes: 'Refutes',
  mutuallySupportive: 'Mutually supportive',
  mutuallyExclusive: 'Mutually exclusive',
  related: 'Related',
  IMPL: 'Supports',
  Impl: 'Supports',
  NAND: 'Refutes',
  Nand: 'Refutes',
  coherence: 'Necessary condition',
}

const MODEL_FAMILY_LABELS = {
  actor: 'People & teams',
  offering: 'Business model',
  execution: 'Work & delivery',
  governance: 'Goals & rules',
  problem: 'Risks & issues',
}

const LAYER_DISPLAY_LABELS = {
  object: 'Business Model',
  subject: 'People & Teams',
  event: 'Activity',
  point: 'Notes & Claims',
  source: 'Sources',
  goal: 'Goals',
}

const BANNED_UI_LABEL_TOKENS = new Set([
  'measuredby',
  'hastarget',
  'haspart',
  'dependson',
  'consideredin',
  'selectedin',
  'opposes',
  'challenges',
  'workspace',
  'notarget',
  'objectkind',
  'subjectkind',
  'pointkind',
  'eventkind',
  'impl',
  'nand',
  'sprt',
  'llr',
  'staging',
  't0',
  't1',
  't2',
  't3',
  't4',
])

const MEASUREMENT_LABELS = {
  met: 'On target',
  unmet: 'Off target',
  failing: 'Off target',
  unknown: 'Pending reading',
  unmeasured: 'No target yet',
  // `_measurement_status_for_goal` returns "no_target" for a goal with no target;
  // without this key the raw backend token rendered on every fresh goal.
  no_target: 'No target yet',
}

export const DRAFT_KIND_OPTIONS = [
  { value: 'core:goal', label: 'Goal', layer: 'Object' },
  { value: 'core:Project', label: 'Initiative', layer: 'Object' },
  { value: 'core:WorkItem', label: 'Work item / Option', layer: 'Object' },
  { value: 'core:indicator', label: 'Indicator', layer: 'Object' },
  { value: 'statement', label: 'Claim', layer: 'Point' },
]

export const CREDIBILITY_TIERS = [
  { value: '', label: 'Default confidence weighting' },
  { value: 'gold', label: 'Gold / verified benchmark' },
  { value: 'high', label: 'High credibility' },
  { value: 'medium', label: 'Medium credibility' },
  { value: 'low', label: 'Low credibility' },
  { value: 'unverified', label: 'Unverified note' },
]

export function sanitizeDisplayText(text, fallback = 'Related link') {
  if (typeof text !== 'string' || !text.trim()) return fallback
  const trimmed = text.trim()
  const lower = trimmed.toLowerCase().replace(/[^a-z]/g, '')
  if (BANNED_UI_LABEL_TOKENS.has(lower)) {
    return fallback
  }
  return trimmed
    .replace(/\bchallenges\b/gi, 'refutes')
    .replace(/\bopposes\b/gi, 'refutes')
}

export function familyLabelForKey(family) {
  return MODEL_FAMILY_LABELS[family] || 'Business model'
}

export function layerLabelForKey(layer) {
  const key = String(layer || '').trim().toLowerCase()
  return LAYER_DISPLAY_LABELS[key] || 'Business Model'
}

export function displayPredicateLabel(candidateOrEdge) {
  if (!candidateOrEdge) return 'Related link'
  const rawPred = candidateOrEdge.predicate || candidateOrEdge.semantics || ''
  if (rawPred === 'access' || candidateOrEdge.semantics === 'access') {
    const q = String(candidateOrEdge.qualifier || '').trim().toLowerCase()
    if (q === 'read') return 'Reads'
    if (q === 'write') return 'Writes'
    if (q === 'read-write') return 'Reads & writes'
    return 'Accesses'
  }
  const canonicalFallback = CANONICAL_PREDICATE_LABELS[rawPred] || 'Related link'
  const explicitLabel = candidateOrEdge.prefLabel || candidateOrEdge.display_label
  if (typeof explicitLabel === 'string' && explicitLabel.trim()) {
    const clean = explicitLabel.trim()
    if (CANONICAL_PREDICATE_LABELS[clean]) return CANONICAL_PREDICATE_LABELS[clean]
    return sanitizeDisplayText(clean, canonicalFallback)
  }
  return canonicalFallback
}

export function statusBadgeForNode(node) {
  if (!node) return { label: 'Live', tone: 'good' }
  if (node.goal_state === 'abandoned') return { label: 'Abandoned', tone: 'bad' }
  if (node.is_terminal) return { label: 'Archived', tone: 'warn' }
  if (node.is_draft || node.status === 'draft') return { label: 'Draft', tone: 'warn' }
  if (node.lifecycle_badge) return { label: sanitizeDisplayText(node.lifecycle_badge, 'Active'), tone: 'good' }
  return { label: 'Active', tone: 'good' }
}

export function measurementBadgeForNode(node) {
  const m = node?.measurement_status
  if (!m) return { label: 'No target yet', tone: 'dim' }
  const label = MEASUREMENT_LABELS[m] || sanitizeDisplayText(String(m), 'Pending reading')
  const tone = m === 'met' ? 'good' : (m === 'unmet' || m === 'failing' ? 'bad' : 'warn')
  return { label, tone }
}

export function confidenceBadgeForNode(node) {
  const epState = node?.ep_state || 'absent'
  if (epState === 'absent') {
    return { label: 'Unmeasured', tone: 'dim' }
  }
  if (epState === 'baseline') {
    return { label: 'Starting estimate', tone: 'warn' }
  }
  if (typeof node?.belief_label === 'string' && node.belief_label.trim()) {
    return { label: sanitizeDisplayText(node.belief_label, 'Measured confidence'), tone: 'good' }
  }
  if (typeof node?.belief === 'number') {
    return { label: `${Math.round(node.belief * 100)}% confidence`, tone: 'good' }
  }
  return { label: 'Unmeasured', tone: 'dim' }
}

export function groundingBadgeForNode(grounding) {
  const stage = String(grounding?.stage || 'emerging').trim().toLowerCase()
  if (stage === 'established') {
    return { label: 'Established', tone: 'good' }
  }
  return { label: 'Emerging', tone: 'warn' }
}

export function supersessionBadgeForState(supersession) {
  if (!supersession || typeof supersession !== 'object') return null
  const band = String(supersession.band || '').trim().toLowerCase()
  if (band === 'settled') {
    return { label: 'Settled', tone: 'dim' }
  }
  if (band === 'likely_superseded') {
    return { label: 'Likely outdated', tone: 'bad' }
  }
  if (band === 'unverified_challenge') {
    return { label: 'Update suggested', tone: 'warn' }
  }
  const fallback = sanitizeDisplayText(supersession.band_label || '', 'Update suggested')
  return { label: fallback, tone: 'warn' }
}

export function safeExternalUrl(url) {
  if (typeof url !== 'string' || !url.trim()) return null
  try {
    const parsed = new URL(url.trim())
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') {
      return parsed.toString()
    }
  } catch {
    return null
  }
  return null
}
