// billingUsage.js — #17106. Plan-dimension usage derivations for the Billing
// usage card: ingest tokens, Postgres storage (decimal bytes), accelerated
// recall. Pure (no React) so node --test can execute every formatter/state.
import { withLimitContact } from './limitContact.js'

// Decimal SI, pinned to product/pricing.json's bytes_per_gb.
export const GB_BYTES = 1_000_000_000
export const MB_BYTES = 1_000_000
export const USAGE_NUDGE_PCT = 80

function trimNum(value, digits = 2) {
  return String(Number(value.toFixed(digits)))
}

export function fmtTokens(n) {
  if (typeof n !== 'number' || !Number.isFinite(n) || n < 0) return '—'
  if (n >= 1_000_000_000) return `${trimNum(n / 1_000_000_000)}B`
  if (n >= 1_000_000) return `${trimNum(n / 1_000_000)}M`
  if (n >= 1_000) return `${trimNum(n / 1_000)}k`
  return String(Math.trunc(n))
}

export function fmtStorage(bytes) {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '—'
  if (bytes >= GB_BYTES) return `${trimNum(bytes / GB_BYTES)} GB`
  if (bytes >= MB_BYTES) return `${trimNum(bytes / MB_BYTES)} MB`
  if (bytes >= 1_000) return `${trimNum(bytes / 1_000)} KB`
  return `${Math.trunc(bytes)} B`
}

export function fmtMb(mb) {
  if (typeof mb !== 'number' || !Number.isFinite(mb) || mb < 0) return '—'
  return trimNum(mb, 1)
}

function finiteNonNeg(n) {
  return typeof n === 'number' && Number.isFinite(n) && n >= 0
}

// Same floor/cap threshold semantics as nodeUsage: the displayed pct never
// crosses a threshold the level has not.
export function usageLevel(used, max) {
  if (!finiteNonNeg(used) || !finiteNonNeg(max)) return null
  if (max === 0) return { used, max: 0, pct: 100, level: 'at_limit' }
  const ratio = used / max
  const pct = ratio >= 1 ? 100 : Math.min(99, Math.floor(ratio * 100))
  return {
    used,
    max,
    pct,
    level: ratio >= 1 ? 'at_limit' : ratio >= USAGE_NUDGE_PCT / 100 ? 'near' : 'ok',
  }
}

export function ingestUsage(team) {
  const used = team ? team.ingest_tokens_used : null
  const limit = team ? team.ingest_tokens_limit : null
  const period = (team && team.ingest_tokens_period) || ''
  const measured = finiteNonNeg(used)
  const limitKnown = finiteNonNeg(limit)
  const limitText = limitKnown ? fmtTokens(limit) : '—'
  if (!measured) {
    return {
      measured: false,
      used: null,
      max: limitKnown ? limit : null,
      pct: null,
      level: null,
      period,
      text: limitKnown ? `— / ${limitText}` : '—',
    }
  }
  const state = limitKnown ? usageLevel(used, limit) : null
  let text = `${fmtTokens(used)} / ${limitText}`
  if (period === 'starter') text += ' starter'
  else if (period) text += ` · ${period}`
  return {
    measured: true,
    used,
    max: limitKnown ? limit : null,
    pct: state ? state.pct : null,
    level: state ? state.level : null,
    period,
    text,
  }
}

export function storageUsage(team) {
  const used = team ? team.postgres_storage_bytes_used : null
  const limit = team ? team.max_postgres_storage_bytes : null
  const measured = finiteNonNeg(used)
  const limitKnown = finiteNonNeg(limit)
  const limitText = limitKnown ? fmtStorage(limit) : null
  if (!measured) {
    return {
      measured: false,
      used: null,
      max: limitKnown ? limit : null,
      pct: null,
      level: null,
      text: '—',
      caption: limitText ? `Storage · ${limitText} included` : 'Storage',
    }
  }
  const state = limitKnown ? usageLevel(used, limit) : null
  return {
    measured: true,
    used,
    max: limitKnown ? limit : null,
    pct: state ? state.pct : null,
    level: state ? state.level : null,
    text: limitText ? `${fmtStorage(used)} / ${limitText}` : fmtStorage(used),
    caption: 'Storage',
  }
}

export function recallUsage(team) {
  const used = team ? team.graph_storage_mb_used : null
  const max = team ? team.max_graph_storage_mb : null
  if (finiteNonNeg(max) && max === 0) {
    return {
      shared: true,
      measured: false,
      used: null,
      max: 0,
      pct: null,
      level: null,
      text: 'Shared',
      caption: 'Accelerated recall',
    }
  }
  if (!finiteNonNeg(max)) {
    return {
      shared: false,
      measured: false,
      used: null,
      max: null,
      pct: null,
      level: null,
      text: '—',
      caption: 'Accelerated recall',
    }
  }
  const measured = finiteNonNeg(used)
  const limitText = `${fmtMb(max)} MB`
  if (!measured) {
    return {
      shared: false,
      measured: false,
      used: null,
      max,
      pct: null,
      level: null,
      text: `— / ${limitText}`,
      caption: 'Accelerated recall',
    }
  }
  const state = usageLevel(used, max)
  return {
    shared: false,
    measured: true,
    used,
    max,
    pct: state.pct,
    level: state.level,
    text: `${fmtMb(used)} MB / ${limitText}`,
    caption: 'Accelerated recall',
  }
}

export function recallNudge(team, hasUpgrade = true) {
  const u = recallUsage(team)
  if (!u || !u.measured || u.level === 'ok') return null
  const tier = team ? team.tier : null
  const free = tier == null || tier === 'free' || tier === 'anon'
  const at = u.level === 'at_limit'
  if (free) {
    const base = at
      ? "You've reached your accelerated recall limit."
      : "You're close to your accelerated recall limit."
    return at
      ? withLimitContact(hasUpgrade ? `${base} Upgrade to keep writing.` : base)
      : (hasUpgrade ? `${base} Upgrade to keep writing.` : base)
  }
  const base = at
    ? "You've reached your accelerated recall allowance."
    : "You're near your accelerated recall allowance."
  return at
    ? withLimitContact(hasUpgrade ? `${base} Upgrade for a higher allowance.` : base)
    : (hasUpgrade ? `${base} Upgrade for a higher allowance.` : base)
}
