// #4335: a missing server-side checkout price id is an OUTAGE, not a pricing
// question. The billing CTAs in this change's scope (Billing plan cards, the
// welcome plan chooser, the API-keys cap notice) must say so truthfully and
// stay in-product; the marketing page is at most a secondary, explicitly-
// labelled "Compare plans" link — never the substitute for an Upgrade CTA.
// Kept as a pure derivation so the decision is executable in node tests (no
// React renderer in this suite).
// Landed since: the header tier badge + error-banner route (#4331 / #4639),
// which now share nudgeRoute/headerUpgradeEligible in upsellGate.js — plus
// #4773's per-tier resolution of the header control itself
// (headerUpgradeCta).

export const CHECKOUT_UNAVAILABLE_REASON =
  'Card checkout is temporarily unavailable — try again shortly'

// A tier the deployment deliberately does NOT sell (the catalog resolved some
// paid tiers, this one is absent — #2789). Distinguishable from an outage, so
// it must not promise a retry that can never succeed.
export const CHECKOUT_NOT_OFFERED_REASON = 'Not offered on this deployment'

// The one permanent, explicitly-secondary destination. It is never the CTA.
export const COMPARE_PLANS_URL = 'https://tortoise.premiselabs.co/#pricing-section'

/**
 * Derive the billing CTA for a tier from the server-resolved price id.
 *
 * - a real price id → the normal `Upgrade` button (enabled, opens checkout)
 * - empty/missing    → a DISABLED `Upgrade` control carrying the honest reason.
 *   `anyConfigured` (the catalog resolved ≥1 paid tier, so this absence is a
 *   deliberate not-offered tier — #2789) selects the non-temporal reason;
 *   otherwise the catalog itself is down.
 *
 * Returns `href: null` in BOTH states on purpose: the CTA is never a link.
 * The secondary "Compare plans" link is rendered separately by the caller.
 *
 * `label` is the control's copy and defaults to the historical `Upgrade`, so
 * every pre-#4386 site is unchanged. Kept as a parameter because the enabled
 * and disabled arms must never disagree about what the control says.
 */
export function checkoutCtaFor(priceId, { anyConfigured = false, label = 'Upgrade' } = {}) {
  if (priceId) {
    return { label, disabled: false, reason: '', priceId, href: null }
  }
  return {
    label,
    disabled: true,
    reason: anyConfigured ? CHECKOUT_NOT_OFFERED_REASON : CHECKOUT_UNAVAILABLE_REASON,
    priceId: '',
    href: null,
  }
}

/**
 * The next configured paid tier STRICTLY ABOVE the org's current tier, in
 * `orderedTiers` order — or null when the deployment sells no higher tier.
 * A cap-notice "Upgrade" must never target the current (or a lower) plan.
 * `orderedTiers` is `planOptions()` order (cheapest first) so the derivation
 * needs no import of the pricing module (and stays executable under node).
 */
export function nextUpgradeTier(currentTier, priceIds, orderedTiers) {
  const currentIdx = orderedTiers.indexOf(currentTier)
  if (currentIdx === -1) return null
  for (let i = currentIdx + 1; i < orderedTiers.length; i++) {
    const tier = orderedTiers[i]
    const priceId = priceIds?.[tier]
    if (priceId) return { tier, priceId }
  }
  return null
}

// The first upgrade from Free is Solo. Never substitute Builder's price
// when the deployment has no Solo price.
export const HEADER_UPGRADE_TIER = 'solo'

const PAID = new Set(['solo', 'pro', 'team'])

/**
 * The paid tier a refusal's checkout should sell, or null when NO plan lifts it.
 *
 * Derived from pricing FACTS (`planFacts()`: maxUsers / maxGraphs / features),
 * never from a hand-kept tier list: a refusal for a feature no tier enables
 * (pricing.json marks it `planned`) or for an organization the caller cannot
 * upgrade must render NO checkout, not name a plan that leaves the gate shut.
 *
 * No refusal context (the Graphs lock line) → the first paid tier, Solo.
 */
export function upgradeTargetTier(refusal, plans) {
  const paid = (plans || []).filter((p) => p && PAID.has(p.tier))
  if (!paid.length) return null
  if (!refusal) return paid[0].tier
  // A request-size/budget ceiling is not a plan limit (tortoise/quota.py).
  if (refusal.resource === 'value_budget') return null
  const feature = typeof refusal.feature === 'string' ? refusal.feature : ''
  // Joining ANOTHER free organization: paying for your own plan does not fix it.
  if (feature === 'team_join') return null
  const free = (plans || []).find((p) => p.tier === 'free') || {}
  if (refusal.resource === 'users' || feature === 'invites') {
    return first(paid, (p) => p.maxUsers == null || p.maxUsers > (free.maxUsers ?? 1))
  }
  if (feature) {
    // A feature the pricing artifact MODELS is purchasable only where it is
    // literally `true` — `"planned"` is not live.
    if ((plans || []).some((p) => p.features && feature in p.features)) {
      return first(paid, (p) => p.features[feature] === true)
    }
    if (feature === 'custom_graphs') {
      return first(paid, (p) => p.maxGraphs == null || p.maxGraphs > (free.maxGraphs ?? 1))
    }
    // A gate the artifact cannot price: never guess a tier.
    return null
  }
  return paid[0].tier
}

function first(plans, pred) {
  const hit = plans.find(pred)
  return hit ? hit.tier : null
}

/**
 * #4773: the header upgrade control, resolved from the server's PER-TIER map.
 *
 * The defect: the control gated on the singular `team.checkout_price_id` — a
 * field the server fills with whatever its CURRENT default happens to be —
 * while its label named a different tier. The moment that default is any tier
 * but the advertised one (or the header offers a per-tier upgrade), the
 * control opens checkout for the wrong price. Resolving the target tier's OWN
 * id removes the failure mode: the label and the price cannot disagree,
 * because only one tier is involved.
 *
 * `priceId` is `''` when the deployment does not sell the target tier (a
 * legitimately partial catalog, #2789 — Solo absent); the caller then renders
 * the plain badge rather than a control with no checkout behind it.
 */
export function headerUpgradeCta(team, tier = HEADER_UPGRADE_TIER) {
  return { tier, priceId: team?.checkout_price_ids?.[tier] || '' }
}

/**
 * The cap-notice upgrade decision, derived from the server-resolved map.
 *
 * - `target`   → the next configured paid tier strictly above the org, or null
 * - `outage`   → a higher tier exists positionally but the catalog resolved
 *                nothing, so the honest DISABLED control must show (never the
 *                marketing link as the substitute CTA)
 * - `hasUpgrade` → whether the "or upgrade to add more" copy is truthful: an
 *                offered upgrade, or one temporarily unavailable; false when
 *                the deployment sells no higher tier (top tier / solo-only).
 */
export function capNoticeUpgrade(team, orderedTiers) {
  const anyConfigured = Object.keys(team?.checkout_price_ids || {}).length > 0
  const target = nextUpgradeTier(team?.tier, team?.checkout_price_ids, orderedTiers)
  const idx = orderedTiers.indexOf(team?.tier)
  const hasHigherTier = idx !== -1 && idx < orderedTiers.length - 1
  const outage = !target && !anyConfigured && hasHigherTier
  return { target, outage, hasUpgrade: Boolean(target) || outage }
}
