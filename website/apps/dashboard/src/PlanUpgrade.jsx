import { checkoutCtaFor } from './billingCta.js'
import { planOptions } from './pricing.js'
import { headerUpgradeEligible } from './upsellGate.js'
import { useId } from 'react'

// A second graph fits Solo. Adding a collaborator still requires Builder.
export function PlanUpgrade({ team, refusal, pending, onUpgrade, onCompare }) {
  const noteId = useId()
  if (!headerUpgradeEligible(team)) return null
  // The organization being joined may differ from the current one.
  if (refusal?.feature === 'team_join') return null
  const needsBuilder = refusal?.resource === 'users' || ['invites', 'hourly_backups'].includes(refusal?.feature)
  const tier = needsBuilder ? 'pro' : 'solo'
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
