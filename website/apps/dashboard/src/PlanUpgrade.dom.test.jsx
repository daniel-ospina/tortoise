import { expect, test, vi } from 'vitest'
import { fireEvent, render } from '@testing-library/react'
import { PlanUpgrade } from './PlanUpgrade.jsx'

test('Free checkout and comparison are separate actions bound to the selected organization', () => {
  const free = { tier: 'free', checkout_price_id: 'builder', checkout_price_ids: { solo: 'one', pro: 'builder' } }
  const props = { team: free, onUpgrade: vi.fn(), onCompare: vi.fn() }
  const view = render(<PlanUpgrade {...props} />)
  const [upgrade, compare] = view.getAllByRole('button')
  expect(upgrade.textContent).toMatch(/Solo.*\$19\/mo/)
  expect(view.getByText(/Extra capacity/)).toBeTruthy()
  expect(compare.textContent).toBe('See other plans')
  fireEvent.click(compare)
  expect(props.onCompare).toHaveBeenCalledOnce()
  expect(props.onUpgrade).not.toHaveBeenCalled()
  fireEvent.click(upgrade)
  expect(props.onUpgrade).toHaveBeenCalledWith('one')

  view.rerender(<PlanUpgrade {...props} team={{ ...free, checkout_price_ids: { pro: 'builder' } }} />)
  expect(view.getByRole('button', { name: /Solo/ }).disabled).toBe(true)
  view.rerender(<PlanUpgrade {...props} refusal={{ feature: 'invites' }} />)
  fireEvent.click(view.getByRole('button', { name: /Builder/ }))
  expect(props.onUpgrade).toHaveBeenLastCalledWith('builder')
  view.rerender(<PlanUpgrade {...props} refusal={{ feature: 'custom_graphs' }} />)
  expect(view.getByRole('button', { name: /Solo/ })).toBeTruthy()
  // No plan enables hourly backups (pricing.json marks it "planned") — an
  // upgrade cannot lift it, so no checkout is offered.
  view.rerender(<PlanUpgrade {...props} refusal={{ feature: 'hourly_backups' }} />)
  expect(view.queryByRole('button')).toBeNull()
  view.rerender(<PlanUpgrade {...props} refusal={{ resource: 'value_budget' }} />)
  expect(view.queryByRole('button')).toBeNull()
  view.rerender(<PlanUpgrade {...props} refusal={{ feature: 'unpriced_feature' }} />)
  expect(view.queryByRole('button')).toBeNull()
  view.rerender(<PlanUpgrade {...props} refusal={{ feature: 'team_join' }} />)
  expect(view.queryByRole('button')).toBeNull()
  view.rerender(<PlanUpgrade {...props} pending />)
  expect(view.getByRole('button', { name: /Opening/ }).disabled).toBe(true)
  view.rerender(<PlanUpgrade {...props} team={{ ...free, subscription_status: 'active' }} />)
  expect(view.queryByRole('button')).toBeNull()
  view.unmount()
})
