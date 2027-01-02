import { checkoutCtaFor, upgradeTargetTier } from './billingCta.js'
import { planFacts, planOptions } from './pricing.js'
import { headerUpgradeEligible } from './upsellGate.js'
import { useId } from 'react'

// Which plan lifts a refusal comes from pricing facts, not a hand-kept list: a
// second graph fits Solo, collaborators and invites need Builder, and a feature
// no tier enables (or a team the caller cannot upgrade) renders no checkout.
export function PlanUpgrade({ team, refusal, pending, onUpgrade, onCompare }) {
  const noteId = useId()
  if (!headerUpgradeEligible(team)) return null
  const tier = upgradeTargetTier(refusal, planFacts())
  if (!tier) return null
  const plan = planOptions().find(p => p.tier === tier)
  if (!plan) return null
  const prices = team.checkout_price_ids || {}
  const cta = checkoutCtaFor(prices[tier], { anyConfigured: Object.keys(prices).length > 0 })
  return (
    <span style={{ display: 'inline-flex', flexDirection: 'column', alignItems: 'flex-start', gap: 6 }}>
      <button type="button" className="btn-primary" disabled={pending || cta.disabled}
        aria-describedby={noteId} onClick={() => onUpgrade(cta.priceId)}>
        {pending ? 'Opening checkout…' : `Upgrade to ${plan.label} · $${plan.price}/mo`}
      </button>
      <button type="button" className="ghost small" onClick={onCompare}>See other plans</button>
      <span className="dim small" id={noteId}>{cta.reason || plan.overageLine}</span>
    </span>
  )
}
