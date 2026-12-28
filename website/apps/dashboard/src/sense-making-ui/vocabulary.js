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

const PACK_DISPLAY_LABELS = {
  core: 'Core',
  dev: 'Dev',
  'project-management': 'Project Management',
  pm: 'Project Management',
  'product-strategy': 'Product Strategy',
  ps: 'Product Strategy',
  gtm: 'GTM',
  finance: 'Finance',
  fin: 'Finance',
  marketing: 'Marketing',
  mkt: 'Marketing',
  venture: 'Venture',
  'agent-ops': 'Agent Ops',
  compliance: 'Compliance',
  legal: 'Legal',
  design: 'Design',
  sales: 'Sales',
  support: 'Support',
  hr: 'HR',
  ops: 'Operations',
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
  'voi',
  'voiscore',
  'ep',
  'consolidationclarify',
  'patternkey',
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

export function packLabelForKey(pack, canonicalKind = '') {
  const rawPack = String(pack || '').trim().toLowerCase()
  const rawKind = String(canonicalKind || '').trim()
  const kindPrefix = rawKind.includes(':') ? rawKind.split(':', 1)[0].trim().toLowerCase() : ''
  const slug = rawPack || kindPrefix
  if (!slug) return null
  if (PACK_DISPLAY_LABELS[slug]) return PACK_DISPLAY_LABELS[slug]
  const humanized = slug
    .replace(/[_-]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .split(' ')
    .filter(Boolean)
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join(' ')
  return humanized ? sanitizeDisplayText(humanized, 'Core') : null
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
  const rawScore = node?.confidence ?? node?.belief
  const score = typeof rawScore === 'number' && Number.isFinite(rawScore) ? rawScore : null
  const label = typeof node?.belief_label === 'string' && node.belief_label.trim()
    ? sanitizeDisplayText(node.belief_label, 'Measured confidence')
    : null
  let tone = 'good'
  if (score !== null) {
    tone = score >= 0.68 ? 'good' : score >= 0.45 ? 'warn' : 'bad'
  } else if (label) {
    const lower = label.toLowerCase()
    if (/refuted|low|unlikely|contradict/.test(lower)) tone = 'bad'
    else if (/moderate|mixed|uncertain|contested/.test(lower)) tone = 'warn'
  }
  if (label) {
    return { label, tone }
  }
  if (score !== null) {
    return { label: `${Math.round(score * 100)}% confidence`, tone }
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

export function resolveSystemName(systemName) {
  if (typeof systemName === 'string' && systemName.trim()) {
    return systemName.trim()
  }
  return 'external system'
}

export function driftHeadlineForSystem(systemName) {
  return `Out of sync with ${resolveSystemName(systemName)}`
}

export function driftSyncActionLabel(systemName) {
  return `Sync to ${resolveSystemName(systemName)}`
}

export function driftOfficialRecordLabel(systemName) {
  return `Official ${resolveSystemName(systemName)} record`
}

export function driftInternalRealityLabel() {
  return 'What internal signals say'
}

export function driftSnoozeActionLabel() {
  return 'Snooze until next sync'
}

export function driftDismissActionLabel() {
  return 'Dismiss'
}

export function driftReadOnlyWritebackNote(systemName) {
  return `Read-only view — syncing back to ${resolveSystemName(systemName)} requires writeback permission.`
}

export function formatRelativeTime(isoTimestamp, nowMs = Date.now()) {
  if (typeof isoTimestamp !== 'string' || !isoTimestamp.trim()) {
    return null
  }
  const parsed = Date.parse(isoTimestamp.trim())
  if (Number.isNaN(parsed)) {
    return null
  }
  const diffSec = Math.max(0, Math.floor((nowMs - parsed) / 1000))
  if (diffSec < 60) {
    return 'just now'
  }
  const diffMin = Math.floor(diffSec / 60)
  if (diffMin < 60) {
    return `${diffMin}m ago`
  }
  const diffHr = Math.floor(diffMin / 60)
  if (diffHr < 24) {
    return `${diffHr}h ago`
  }
  const diffDays = Math.floor(diffHr / 24)
  if (diffDays < 30) {
    return `${diffDays}d ago`
  }
  const diffMonths = Math.floor(diffDays / 30)
  return `${diffMonths}mo ago`
}

export function formatLastSyncedAgo(isoTimestamp, nowMs = Date.now()) {
  const rel = formatRelativeTime(isoTimestamp, nowMs)
  return rel ? `Last synced ${rel}` : null
}

export function realityConfidenceBadge(realityConfidence) {
  if (typeof realityConfidence !== 'number' || Number.isNaN(realityConfidence)) {
    return { label: 'Needs review', tone: 'warn' }
  }
  if (realityConfidence <= 0.35) {
    return { label: 'Strong disagreement', tone: 'bad' }
  }
  if (realityConfidence <= 0.7) {
    return { label: 'Moderate disagreement', tone: 'warn' }
  }
  return { label: 'Early disagreement', tone: 'warn' }
}

export function realityConfidenceSummary(realityConfidence) {
  if (typeof realityConfidence !== 'number' || Number.isNaN(realityConfidence)) {
    return 'Recent internal signals disagree with the official record.'
  }
  const pct = Math.round(Math.max(0, Math.min(1, realityConfidence)) * 100)
  if (realityConfidence <= 0.35) {
    return `Strong disagreement with the official record (${pct}% alignment across recent signals).`
  }
  if (realityConfidence <= 0.7) {
    return `Moderate disagreement with the official record (${pct}% alignment across recent signals).`
  }
  return `Early disagreement with the official record (${pct}% alignment across recent signals).`
}

export function plainSignalCredibilityLabel(tier) {
  const clean = String(tier || '').trim().toLowerCase()
  if (!clean) return null
  if (clean === 't0' || clean === 'gold') return 'Verified primary source'
  if (clean === 't1' || clean === 'high') return 'High credibility'
  if (clean === 't2' || clean === 'medium') return 'Medium credibility'
  if (clean === 't3' || clean === 'low') return 'Supporting note'
  if (clean === 't4' || clean === 'unverified') return 'Unverified note'
  return null
}

const CLARIFY_KIND_LABELS = {
  merge_entities: 'Possible duplicate',
  entity_hold: 'Possible entity match',
  bridge_to_spine: 'Suggested connection',
  promote_claim: 'Suggested update',
}

export function clarifyKindLabel(kind) {
  const key = String(kind || '').trim().toLowerCase()
  return CLARIFY_KIND_LABELS[key] || 'Suggested improvement'
}

export function clarifyConfidenceBadge(confidence) {
  if (typeof confidence !== 'number' || Number.isNaN(confidence)) {
    return { label: 'Needs your input', tone: 'warn', isHigh: false }
  }
  const pct = Math.round(Math.max(0, Math.min(1, confidence)) * 100)
  if (confidence >= 0.85) {
    return { label: `High confidence (${pct}%)`, tone: 'good', isHigh: true }
  }
  return { label: `Needs your input (${pct}%)`, tone: 'warn', isHigh: false }
}

export function clarifyBatchAcceptLabel(count) {
  return `Accept high-confidence (${count})`
}

export function clarifySubtitle() {
  return 'Top questions where your input sharpens the map.'
}

export function clarifyEmptyMessage() {
  return 'Everything looks clear — no open questions waiting for your input.'
}

export function clarifyReadOnlyNote() {
  return 'Read-only view — accepting, snoozing, or dismissing questions requires a contributor or owner role.'
}
