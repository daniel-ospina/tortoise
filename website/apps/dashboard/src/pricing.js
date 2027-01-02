// #1623: plan display data for the dashboard Billing page — a build-time
// import of product/pricing.json (single source of truth, same file the
// server's tier limits and the marketing product.html pricing grid read).
// The imported DATA cannot drift — this IS the file. The tier DISPLAY names
// below (TIER_LABELS) are a separate hand-maintained map, guarded against
// product.html's `labels` map by
// tests/test_website_static.py::TestDisplayLabelParity (#4336).
//
// Price ids are NOT here: they stay server-resolved (STRIPE_PRICE_IDS via
// /v1/team's checkout_price_ids — the client never hardcodes Stripe ids,
// #310/#1623).
import pricing from '../../../../product/pricing.json'

export const PLAN_TIERS = ['free', 'solo', 'pro', 'team']

// anon = unclaimed zero-email teams (internal tier, #1082) — never shown in
// the grid; the current-plan card humanizes it as Free.
// #4336: the `pro` tier renders as "Builder" — the internal tier key stays
// `pro` (Stripe price ids, pricing.json keys, quota/tier code).
export const TIER_LABELS = {
  free: 'Free',
  solo: 'Solo',
  pro: 'Builder',
  team: 'Team',
  anon: 'Free',
}

export const STATUS_LABELS = {
  active: 'Active',
  trialing: 'Trial',
  past_due: 'Past due',
  canceled: 'Canceled',
  unpaid: 'Unpaid',
}

// Public plan options for the grid (anon excluded — internal quota tier).
export function planOptions() {
  return PLAN_TIERS.map((tier) => {
    const t = pricing.tiers[tier]
    if (!t) return null
    const graphs = t.max_graphs_per_team == null ? 'Unlimited graphs' : `${fmtInt(t.max_graphs_per_team)} graph${t.max_graphs_per_team > 1 ? 's' : ''}`
    const users = t.max_users_per_team == null ? 'Unlimited collaborators' : `${fmtInt(t.max_users_per_team)} collaborator${t.max_users_per_team > 1 ? 's' : ''}`
    const keys = t.max_api_keys == null ? 'Unlimited API keys' : `${fmtInt(t.max_api_keys)} API keys`
    const ingest = t.included_ingest_tokens_per_month != null
      ? `${fmtTokens(t.included_ingest_tokens_per_month)} ingest tokens / mo`
      : t.included_ingest_tokens != null
        ? `${fmtTokens(t.included_ingest_tokens)} starter ingest tokens`
        : null
    const storage = t.max_postgres_storage_bytes != null
      ? `${fmtStorage(t.max_postgres_storage_bytes)} storage`
      : null
    const recall = t.max_graph_storage_mb > 0
      ? `${fmtInt(t.max_graph_storage_mb)} MB accelerated recall`
      : 'Shared accelerated recall'
    const limits = [
      graphs,
      users,
      keys,
      'Unlimited integrations',
      'Memory auto-save & auto-injection',
      ...(ingest ? [ingest] : []),
      ...(storage ? [storage] : []),
      recall,
      ...(t.features?.advanced_permission_management ? ['Advanced permission management'] : []),
      ...(t.support === 'priority' ? ['Priority support'] : []),
    ]
    return {
      tier,
      label: TIER_LABELS[tier],
      price: t.price_usd_monthly ?? 0,
      limits,
      overage: Boolean(t.overage),
      // #4815: the disclosure a metered tier must show on the plan card the
      // user upgrades from. The STRING is pricing.json's own
      // `display.overage_line` (never a second hardcoded copy of the price);
      // null for a non-metered tier, so the card renders no line at all.
      overageLine: t.overage ? (pricing.display?.overage_line ?? null) : null,
      popular: tier === 'pro',
    }
  }).filter(Boolean)
}

// The machine-readable facts each plan's limits/features carry, in planOptions
// order (cheapest first). `billingCta.upgradeTargetTier` derives WHICH plan
// lifts a refusal from these, so a hardcoded tier list cannot disagree with the
// price of record.
export function planFacts() {
  return PLAN_TIERS.map((tier) => {
    const t = pricing.tiers[tier]
    if (!t) return null
    return {
      tier,
      maxUsers: t.max_users_per_team ?? null,
      maxGraphs: t.max_graphs_per_team ?? null,
      features: t.features || {},
    }
  }).filter(Boolean)
}

function fmtInt(n) {
  return Number(n).toLocaleString('en-US')
}

function fmtTokens(n) {
  if (n >= 1_000_000) {
    const m = n / 1_000_000
    return `${Number.isInteger(m) ? m : m.toFixed(1)}M`
  }
  if (n >= 1_000) {
    const k = n / 1_000
    return `${Number.isInteger(k) ? k : k.toFixed(1)}k`
  }
  return fmtInt(n)
}

function fmtStorage(bytes) {
  if (bytes >= 1_000_000_000) {
    const gb = bytes / 1_000_000_000
    return `${Number.isInteger(gb) ? gb : gb.toFixed(2).replace(/0$/, '')} GB`
  }
  const mb = Math.round(bytes / 1_000_000)
  return `${fmtInt(mb)} MB`
}

// Limits for the current-plan card (fall back to free when the tier is
// unknown/anon — the server already resolves stored caps; this is display).
export function planForTier(tier) {
  return pricing.tiers[tier] || pricing.tiers.free
}
